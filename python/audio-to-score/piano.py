"""Solo piano recording -> two-hand (grand staff) score. Web app on http://127.0.0.1:7861 (page: web/index.html)."""
import base64
import copy
import html
import json
import math
import re
from fractions import Fraction
import shutil
import subprocess
import sys
import tempfile
import wave
import threading
import time
import traceback
import urllib.parse
import uuid
import zipfile
import xml.etree.ElementTree as ET
from pathlib import Path

import librosa
import numpy as np
import mido
import pretty_midi
import verovio
from music21 import chord, clef, expressions, instrument, key, layout, metadata, meter, note, stream, tempo
from piano_transcription_inference import sample_rate
from beat_this.inference import File2Beats
from fastapi import FastAPI, Form, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from playwright.sync_api import sync_playwright
from pydantic import BaseModel
import uvicorn
from transcription import bytedance
from sheet_labels import (SheetError, SHEET_STAGES, NAMING, audiveris_command,
                          pdf_info, recognize, note_positions, annotate_pdf, pdf_previews, validate_style,
                          ai_model, clean_pdf, tracer_command, image_to_pdf, IMAGE_TYPES,
                          FONTS, FONT_CSS, rgb, contrast_color, recognition_copy, RECOGNITION_VERSION,
                          music_symbols, place_symbols, tuplet_marks, broken_bars, broken_bar_list, CLEARLY_FEWER,
                          restore_dropped_bars, printed_clefs, omr_clefs, clef_bars,
                          homr_command, homr_read, fix_zero_divisions, metronome_mark, pedal_marks, pedal_spans, omr_grid, pdf_grid,
                          tempo_marks, tempo_bars, TEMPO_TERMS, TEMPO_WORDS, SLOWER, FASTER, BACK)

# Recognized sheets often have odd chord/beam markup Verovio reports but engraves fine;
# a real failure still raises in render().
verovio.enableLog(verovio.LOG_OFF)
BEATS = None  # beat_this tracker, loaded on first run
SOUNDFONT = str(Path(__file__).parent / "soundfonts" / "GeneralUser-GS.sf2")
WORK = (Path(tempfile.gettempdir()) / "piano-to-score").resolve()  # results live here; the web server may serve only this folder
WORK.mkdir(exist_ok=True)
KEEP_DAYS = 7  # uploads and results older than this are deleted at startup and on each new upload


def sweep_work():
    """Delete WORK folders and files last changed more than KEEP_DAYS ago."""
    old = time.time() - KEEP_DAYS * 86400
    for item in WORK.iterdir():
        try:
            expired = item.stat().st_mtime < old
        except FileNotFoundError:
            continue
        if expired:
            shutil.rmtree(item, ignore_errors=True) if item.is_dir() else item.unlink(missing_ok=True)
            if not item.exists():
                SOURCES.pop(item.name, None)
                SHEETS.pop(item.name, None)


def beat_pos(t, beats):
    """Seconds -> position in beats, following the tracked beats (linear beyond the ends)."""
    t = np.asarray(t, dtype=float)
    p = np.diff(beats)
    inside = np.interp(t, beats, np.arange(len(beats)))
    before = (t - beats[0]) / p[0]
    after = len(beats) - 1 + (t - beats[-1]) / p[-1]
    return np.where(t < beats[0], before, np.where(t > beats[-1], after, inside))


def assign_hands(groups, lh=48.0, rh=72.0):
    """For each onset group (sorted pitches), how many of the lowest notes go to the left hand.

    Picks the split that keeps each hand near where it has been playing,
    within a reachable span (<= 14 semitones, <= 5 notes).
    """
    # ponytail: greedy per-onset choice; hand crossings and wide arpeggios need a lookahead/HMM.
    splits = []
    for ps in groups:
        def cost(k):
            total = 0.0
            for hand, centre in ((ps[:k], lh), (ps[k:], rh)):
                if hand:
                    total += abs(sum(hand) / len(hand) - centre)
                    total += 100 * (hand[-1] - hand[0] > 14) + 100 * (len(hand) > 5)
            return total
        k = min(range(len(ps) + 1), key=cost)
        if k:
            lh = 0.7 * lh + 0.3 * sum(ps[:k]) / k
        if k < len(ps):
            rh = 0.7 * rh + 0.3 * sum(ps[k:]) / (len(ps) - k)
        lh = min(lh, rh - 7)  # keep the hands from swapping places
        splits.append(k)
    return splits


def spell(p, k):
    """Respell a pitch to fit key k: scale notes as in the key, others sharp in sharp keys, flat in flat keys."""
    names = {s.name for s in k.getPitches()}
    out = p
    for cand in [p] + p.getAllCommonEnharmonics():
        if cand.name in names:
            out = cand
            break
    else:
        if p.accidental is not None and (p.accidental.alter > 0) != (k.sharps >= 0):
            out = p.getEnharmonic()
    if out.accidental is not None and out.accidental.alter == 0:
        out = copy.deepcopy(out)
        out.accidental = None  # notes made from MIDI numbers carry an explicit natural that would print as ♮
    return out


def meter_from(beats, downbeats):
    """(beats per bar, beat index of the first downbeat); 4 and the first beat when there are no downbeats."""
    idx = np.searchsorted(beats, downbeats)
    counts = np.diff(idx)
    n = int(np.bincount(counts).argmax()) if len(counts) else 4
    return (n if 2 <= n <= 7 else 4), (int(idx[0]) if len(idx) else 0)


def split_voices(groups, slack=0.5):
    """One hand's onset groups [(start, [(pitch, length), ...])] -> (upper, lower) voices of (start, pitches, length).

    A held note keeps sounding in its own voice while other notes move in the second voice.
    Overlaps of <= `slack` beats are treated as legato and clipped instead of opening a voice.
    Within a voice nothing overlaps.
    """
    # ponytail: greedy, at most 2 voices per hand; three-voice textures get clipped.
    voices, end = ([], []), [0.0, 0.0]
    for start, notes in groups:
        lengths = sorted({l for _, l in notes})
        subsets = [notes] if len(lengths) == 1 else [
            [n for n in notes if n[1] == lengths[0]], [n for n in notes if n[1] != lengths[0]]]
        subsets.sort(key=lambda s: -max(p for p, _ in s))  # upper subset first
        def rank(v):  # lower is better: voice still in use and free > legato overlap > idle voice > busy
            overlap = end[v] - start
            in_use = voices[v] and end[v] > start - 1
            return (0 if overlap <= 0 and in_use else 1 if 0 < overlap <= slack else 2 if overlap <= 0 else 3,
                    end[v] if overlap > slack else v)
        for i, sub in enumerate(subsets):
            # mixed lengths at one onset: upper part -> voice 0, lower -> voice 1
            v = i if len(subsets) == 2 else min((0, 1), key=rank)
            if voices[v] and end[v] > start:  # cut the previous note so the voice doesn't overlap itself
                s0, ps, _ = voices[v][-1]
                voices[v][-1] = (s0, ps, start - s0)
            length = min(l for _, l in sub)
            voices[v].append((start, sorted(p for p, _ in sub), length))
            end[v] = start + length
    return voices


def beat_step(beats):
    """Typical beat length. When the tracker mixes levels (long, long, short, short...) the short one is the beat."""
    gaps = np.diff(beats)
    med, short = float(np.median(gaps)), float(np.percentile(gaps, 20))
    if short < 0.75 * med and np.mean(np.abs(gaps - short) <= 0.15 * short) >= 0.25:
        return short
    return med


def fill_bars(beats, downbeats):
    """Repair bars where the tracker missed, added or unevenly placed beats.

    A bar between two downbeats that is as long as the usual number of beats per bar but holds a different number
    of beats gets that many evenly spaced beats instead. Bars that are really shorter or longer stay as found.
    """
    beats = np.asarray(beats, dtype=float)
    if len(beats) < 2 or len(downbeats) < 2:
        return beats
    step = beat_step(beats)
    sizes = [round((b - a) / step) for a, b in zip(downbeats[:-1], downbeats[1:])]
    per_bar = int(np.bincount(sizes).argmax())
    # Lead-in before the first downbeat and the tail after the last one: evenly spaced at the beat length.
    lead = round((downbeats[0] - beats[0]) / step)
    out = list(downbeats[0] - step * np.arange(lead, 0, -1))
    for a, b, size in zip(downbeats[:-1], downbeats[1:], sizes):
        inside = beats[(beats >= a - step / 4) & (beats < b - step / 4)]
        if len(inside) != per_bar and size == per_bar:
            inside = a + (b - a) * np.arange(per_bar) / per_bar
        out.extend(inside)
    out.extend(downbeats[-1] + step * np.arange(max(0, round((beats[-1] - downbeats[-1]) / step)) + 1))
    return np.array(out)


def beat_grid(onsets):
    """Onsets in beats -> {beat number: 3 or 4}: triplet eighths where they fit clearly better than 16ths."""
    by_beat = {}
    for x in onsets:
        by_beat.setdefault(int(np.floor(x)), []).append(x - np.floor(x))
    grid = {}
    for b, fracs in by_beat.items():
        err = lambda div: sum(abs(f - round(f * div) / div) for f in fracs)
        # Bias toward 16ths: beat-tracking jitter alone shouldn't turn a beat into triplets.
        grid[b] = 3 if err(3) < 0.5 * err(4) else 4
    return grid


def pedal_from_cc(changes):
    """Sustain-pedal control changes [(time, value)] -> [(down, up)] seconds."""
    spans, down = [], None
    for t, v in sorted(changes):
        if v >= 64 and down is None:
            down = t
        elif v < 64 and down is not None:
            spans.append((down, t))
            down = None
    return spans + ([(down, float("inf"))] if down is not None else [])


def to_score(events, beats, downbeats=(), pedals=()):
    """Note events (seconds) + beat/downbeat times + pedal spans -> (music21 grand-staff Score, key, bpm, hand per event,
    [[score seconds, recording seconds] per beat]).

    Each beat is a quarter note, split into 16ths, or into triplet eighths where the playing is in threes.
    """
    # ponytail: one meter for the whole piece, bars aligned to the first downbeat; meter changes need per-bar barlines.
    beats = fill_bars(beats, downbeats)
    per_bar, d0 = meter_from(beats, downbeats)
    on = beat_pos([e["onset_time"] for e in events], beats)
    off = beat_pos([e["offset_time"] for e in events], beats)
    origin = d0 - per_bar * np.ceil((d0 - on.min()) / per_bar)  # bar line at or before the first note
    grid = beat_grid(on - origin)

    def q(b):
        x = b - origin
        i = int(np.floor(x))
        div = grid.get(i, 4)
        return i + Fraction(round((x - i) * div), div)

    groups = {}
    for i, (e, a, b) in enumerate(zip(events, on, off)):
        start = q(a)
        shortest = Fraction(1, grid.get(int(np.floor(a - origin)), 4))
        groups.setdefault(start, []).append((e["midi_note"], max(shortest, q(b) - start), i))
    hands, hand_of = {"lh": {}, "rh": {}}, ["r"] * len(events)
    starts = sorted(groups)
    sorted_groups = [sorted(groups[s]) for s in starts]
    for start, notes, k in zip(starts, sorted_groups, assign_hands([[p for p, _, _ in g] for g in sorted_groups])):
        for _, _, i in notes[:k]:
            hand_of[i] = "l"
        if notes[:k]:
            hands["lh"][start] = [(p, l) for p, l, _ in notes[:k]]
        if notes[k:]:
            hands["rh"][start] = [(p, l) for p, l, _ in notes[k:]]
    bpm = 60.0 / beat_step(beats)

    score = stream.Score()
    for name, cl in (("rh", clef.TrebleClef()), ("lh", clef.BassClef())):
        part = stream.PartStaff()
        part.insert(0, instrument.Piano())
        part.insert(0, cl)
        part.insert(0, meter.TimeSignature(f"{per_bar}/4"))
        if name == "rh":
            part.insert(0, tempo.MetronomeMark(number=round(bpm)))
        upper, lower = split_voices(sorted(hands.get(name, {}).items()))
        for vid, items in (("1", upper), ("2", lower)):
            if not items:
                continue
            voice = stream.Voice(id=vid)
            for start, pitches, length in items:
                n = chord.Chord(pitches) if len(pitches) > 1 else note.Note(pitches[0])
                n.quarterLength = length
                voice.insert(start, n)
            part.insert(0, voice)
        score.insert(0, part)
    k = score.analyze("key")
    for part in score.parts:
        part.insert(0, key.KeySignature(k.sharps))
        for n in part.recurse().notes:
            if n.isChord:
                n.pitches = tuple(spell(p, k) for p in n.pitches)
            else:
                n.pitch = spell(n.pitch, k)
    # Pedal marks go under the left hand (the right hand if the left is silent), from the first to the last
    # note struck while the pedal is down.
    rh_part, lh_part = score.parts
    pedal_part = lh_part if lh_part.recurse().notes else rh_part
    struck = sorted(((n.offset, n) for n in pedal_part.recurse().notes), key=lambda x: x[0])
    for down, up in pedals:
        lo = q(beat_pos([down], beats)[0])
        hi = q(beat_pos([up], beats)[0]) if np.isfinite(up) else float("inf")
        held = [n for o, n in struck if lo <= o < hi]
        if held:
            pedal_part.insert(0, expressions.PedalMark(held[0], held[-1]) if len(held) > 1
                              else expressions.PedalMark(held[0]))
    score.insert(0, layout.StaffGroup(list(score.parts), symbol="brace"))
    score = score.makeNotation()
    for part in score.parts:  # makeNotation numbers voices from 0; MusicXML readers expect 1, 2
        for m in part.getElementsByClass(stream.Measure):
            for i, v in enumerate(m.voices):
                v.id = str(i + 1)
    beat_sec = 60.0 / round(bpm)  # the score plays at the rounded metronome mark
    timing = [[round((j - origin) * beat_sec, 3), round(float(t), 3)] for j, t in enumerate(beats)]
    return score, k, bpm, hand_of, timing


class UserError(Exception):
    """A problem the user can fix; the message is shown to them as is."""


# Runs in the print page: color heads and center a name in each, sized like the PDF labels.
# fill is a presentation attribute, so the player's "playing" highlight CSS still wins.
STYLE_NOTES_JS = """async ({notes, font, faces}) => {
  for (const [family, url] of faces) document.fonts.add(await new FontFace(family, `url(${url})`, {weight: '700'}).load());
  const ns = 'http://www.w3.org/2000/svg';
  for (const [id, filled, fill, text, ink] of notes) {
    const head = document.getElementById(id)?.querySelector('.notehead');
    if (!head) continue;
    if (fill) head.setAttribute('fill', fill);
    if (!text) continue;
    const box = head.getBBox(), t = document.createElementNS(ns, 'text');
    t.textContent = text;
    t.setAttribute('class', 'note-name');
    t.setAttribute('x', box.x + box.width / 2);
    t.setAttribute('y', box.y + box.height / 2);
    t.setAttribute('font-size', box.height * (filled ? 0.72 : 0.55));
    t.setAttribute('font-family', font);
    t.setAttribute('font-weight', '700');
    t.setAttribute('text-anchor', 'middle');
    t.setAttribute('dominant-baseline', 'central');
    t.setAttribute('fill', ink);
    head.appendChild(t);
    const room = box.width * (filled ? 0.76 : 0.57);
    if (t.getComputedTextLength() > room) { t.setAttribute('textLength', room); t.setAttribute('lengthAdjust', 'spacingAndGlyphs'); }
  }
  return [...document.querySelectorAll('.score-page > svg')].map(svg => svg.outerHTML);
}"""


TRILL_SPEED = 8  # notes per second
FERMATA_MAX_EXTRA_MS = 2000  # a fermata roughly doubles its note, up to this much extra


def perform_symbols(tk, midi_path, xml_path):
    """Play what Verovio's MIDI leaves flat: trills (fast alternation with the next note up in
    the key), fermatas (the note held about twice as long) and the pedal on both hands (Verovio
    pedals only the staff a mark sits under). Holds slow the MIDI tempo during
    the note, so note positions stay put; returns the matching time warp (ms -> ms) for the
    score's note and bar times."""
    mei = tk.getMEI()
    trills = re.findall(r'<trill\b[^>]*startid="#([^"]+)"', mei)
    fermatas = re.findall(r'<fermata\b[^>]*startid="#([^"]+)"', mei)
    if not trills and not fermatas and '<pedal ' not in mei:
        return lambda t: t
    midi = mido.MidiFile(str(midi_path))
    tracks = []
    for track in midi.tracks:
        tick, events = 0, []
        for msg in track:
            tick += msg.time
            events.append([tick, 0, msg])
        tracks.append(events)
    tempos = sorted((t, m.tempo) for events in tracks for t, _, m in events if m.type == "set_tempo") or [(0, 500000)]

    def tempo_at(tick):
        return [tempo for t, tempo in tempos if t <= tick][-1] if tempos[0][0] <= tick else tempos[0][1]

    def tick_at(ms):
        tick, clock = 0, 0.0
        for i, (t, tempo) in enumerate(tempos):
            end = tempos[i + 1][0] if i + 1 < len(tempos) else float("inf")
            span = (end - max(t, tick)) * tempo / midi.ticks_per_beat / 1000
            if clock + span >= ms:
                return round(max(t, tick) + (ms - clock) * 1000 * midi.ticks_per_beat / tempo)
            clock, tick = clock + span, end
        return tick

    def timing(eid):  # symbols often point at a chord; Verovio times only its notes
        v = tk.getMIDIValuesForElement(eid)
        chord = None if v else re.search(rf'<chord xml:id="{re.escape(eid)}"[^>]*>(.*?)</chord>', mei, re.S)
        first = chord and re.search(r'<note xml:id="([^"]+)"', chord[1])
        return tk.getMIDIValuesForElement(first[1]) if first else v

    holds = {}  # start ms -> (duration ms, slow-down factor); one hold per moment, even across staves
    for nid in fermatas:
        v = timing(nid)
        if v.get("duration", 0) > 0:
            d = max(v["duration"], holds.get(v["time"], (0, 1))[0])
            holds[v["time"]] = (d, (d + min(d, FERMATA_MAX_EXTRA_MS)) / d)
    kept, end = {}, -1  # overlapping holds (fermatas on different beats of one long note) keep the first
    for start in sorted(holds):
        if start >= end:
            kept[start], end = holds[start], start + holds[start][0]
    holds = kept
    fifths = int((re.search(r"<fifths>(-?\d+)</fifths>", Path(xml_path).read_text()) or [0, 0])[1])
    scale = {(7 * fifths + step) % 12 for step in (0, 2, 4, 5, 7, 9, 11)}
    for nid in trills:
        v = timing(nid)
        if not v.get("duration"):
            continue
        start, end = tick_at(v["time"]), tick_at(v["time"] + v["duration"])
        for events in tracks:
            on = next((e for e in events if e[2].type == "note_on" and e[2].velocity and e[2].note == v["pitch"]
                       and abs(e[0] - start) <= 2), None)
            if on is None:
                continue
            ends = lambda e: (e is not on and e[0] >= on[0] and getattr(e[2], "note", None) == v["pitch"]
                              and (e[2].type == "note_off" or (e[2].type == "note_on" and not e[2].velocity)))
            off = next((e for e in events if ends(e)), None)
            upper = next(p for p in range(v["pitch"] + 1, v["pitch"] + 3) if p % 12 in scale or p == v["pitch"] + 2)
            seconds = v["duration"] / 1000 * holds.get(v["time"], (0, 1))[1]
            count = max(2, round(seconds * TRILL_SPEED))
            step = (end - on[0]) / count
            events[:] = [e for e in events if e is not on and e is not off]
            for k in range(count):
                pitch, a, b = (v["pitch"], upper)[k % 2], round(on[0] + k * step), round(on[0] + (k + 1) * step)
                events += [[a, 1, on[2].copy(note=pitch, time=0)], [b, 0, mido.Message("note_off", channel=on[2].channel, note=pitch, velocity=0)]]
            break
    pedal = sorted({(e[0], e[2].value) for events in tracks for e in events  # a change: lift, then press
                    if e[2].type == "control_change" and e[2].control == 64})
    for events in tracks:
        channel = next((e[2].channel for e in events if e[2].type == "note_on"), None)
        if channel is not None and pedal:
            events[:] = [e for e in events if not (e[2].type == "control_change" and e[2].control == 64)]
            events += [[t, 0, mido.Message("control_change", channel=channel, control=64, value=v)] for t, v in pedal]
    for start_ms, (duration, factor) in holds.items():
        a, b = tick_at(start_ms), tick_at(start_ms + duration)
        tracks[0] += [[a, 2, mido.MetaMessage("set_tempo", tempo=round(tempo_at(a) * factor), time=0)],
                      [b, 0, mido.MetaMessage("set_tempo", tempo=tempo_at(b), time=0)]]
    for i, events in enumerate(tracks):
        events.sort(key=lambda e: (e[0], e[1]))  # same tick: note-offs/restores, then holds, then notes
        track, last = mido.MidiTrack(), 0
        for tick, _, msg in events:
            track.append(msg.copy(time=tick - last))
            last = tick
        midi.tracks[i] = track
    midi.save(str(midi_path))
    return lambda t: t + sum(min(max(t - s, 0), d) * (f - 1) for s, (d, f) in holds.items())


def note_styles(tk, pages, naming, style):
    """[id, filled, head color, name, name color] for every note Verovio drew. Pitch letter
    comes from the score itself (written spelling, like the sheet labels)."""
    rows = []
    for svg in pages:
        for nid in re.findall(r'<g id="([^"]+)" class="note"', svg):
            attr = tk.getElementAttr(nid)
            if attr.get("pname") not in NAMING[naming]:
                continue
            step, filled = attr["pname"], attr.get("dur") not in ("1", "2", "breve", "long")
            fill = style["note_colors"][step] if style["color_notes"] else None
            if style["label_color"] != "auto":
                ink = style["label_color"]
            else:  # same rule as the PDF labels: contrast on filled heads, dark in hollow rings
                ink = "#000000" if not filled or contrast_color(rgb(fill or "#000000")) == (0, 0, 0) else "#ffffff"
            rows.append([nid, filled, fill, NAMING[naming][step] if style["show_names"] else None, ink])
    return rows


def render(xml_path, out_pdf, out_midi, naming="letters", style=None):
    """MusicXML -> (SVG pages, {note id: [start ms, end ms]}, bar start ms); also writes the PDF and a MIDI
    whose timing matches. With a style (validate_style), noteheads get colors and/or names on both."""
    tk = verovio.toolkit(False)
    tk.setResourcePath(str(Path(verovio.__file__).parent / "data"))
    tk.setOptions({"pageWidth": 2100, "pageHeight": 2970, "scale": 40, "adjustPageHeight": False})
    if not tk.loadFile(str(xml_path)):
        raise UserError("The recognized music could not be rendered. Try a clearer PDF.")
    pages = [tk.renderToSVG(i + 1) for i in range(tk.getPageCount())]
    if not pages:
        raise UserError("Score rendering failed; the MusicXML download is still usable.")
    # Same toolkit -> SVG note ids, MIDI and timemap all agree, so playback and highlighting stay in sync.
    out_midi.write_bytes(base64.b64decode(tk.renderToMIDI()))
    notes, bars = {}, []
    for ev in tk.renderToTimemap({"includeMeasures": True, "includeRests": False}):
        if "measureOn" in ev:
            bars.append(ev["tstamp"])
        for i in ev.get("on", []):
            notes[i] = [ev["tstamp"], ev["tstamp"]]
        for i in ev.get("off", []):
            if i in notes:
                notes[i][1] = ev["tstamp"]
    warp = perform_symbols(tk, out_midi, xml_path)
    notes = {i: [warp(a), warp(b)] for i, (a, b) in notes.items()}
    bars = [warp(b) for b in bars]
    printable = "".join(f'<div class="score-page">{s}</div>' for s in pages)
    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page()
        page.set_content("<html><head><style>"
                         "@page { size: A4; margin: 0; }"
                         "body { margin: 0; }"
                         ".score-page { width: 210mm; height: 297mm; break-after: page; overflow: hidden; }"
                         ".score-page:last-child { break-after: auto; }"
                         ".score-page > svg { display: block; width: 100%; height: 100%; }"
                         f"</style></head><body>{printable}</body></html>")
        if style:
            font = FONTS[style["font"]]
            faces = ([[FONT_CSS[style["font"]].split(",")[0].strip("'"),
                       "data:font/ttf;base64," + base64.b64encode(font.read_bytes()).decode()]]
                     if isinstance(font, Path) else [])
            pages = page.evaluate(STYLE_NOTES_JS, {"notes": note_styles(tk, pages, naming, style),
                                                   "font": FONT_CSS[style["font"]], "faces": faces})
        page.pdf(path=str(out_pdf), format="A4", prefer_css_page_size=True, print_background=True)
        browser.close()
    return pages, notes, bars


def files_url(path):
    """URL under /files for a file in WORK (the only folder the server exposes)."""
    return "/files/" + urllib.parse.quote(Path(path).resolve().relative_to(WORK).as_posix())


def player_html(pages, notes):
    """Score pages + note timings; the page highlights notes as they play and seeks on click."""
    data = html.escape(json.dumps([[i, s, e] for i, (s, e) in notes.items()]))
    sheets = "".join(f'<div class="follow-page">{s}</div>' for s in pages)
    return f'<div class="follow" data-notes="{data}">{sheets}</div>'


def transkun(audio, midi_path):
    """-> (note events, pedal spans) in the same shape the ByteDance engine gives."""
    subprocess.run([str(Path(sys.executable).parent / "transkun"), audio, str(midi_path)],
                   check=True, capture_output=True, timeout=1800)
    insts = pretty_midi.PrettyMIDI(str(midi_path)).instruments
    events = [{"onset_time": n.start, "offset_time": n.end, "midi_note": n.pitch, "velocity": n.velocity}
              for inst in insts for n in inst.notes]
    return events, pedal_from_cc([(c.time, c.value) for inst in insts for c in inst.control_changes if c.number == 64])


MAX_MINUTES = 20
AUDIO_TYPES = {".mp3", ".wav", ".m4a", ".flac", ".aiff", ".aif", ".ogg", ".webm", ".mp4"}


def is_link(text):
    """Only plain http(s) links reach yt-dlp (no options, no local paths)."""
    u = urllib.parse.urlparse(text.strip())
    return u.scheme in ("http", "https") and bool(u.netloc) and not text.strip().startswith("-")


def download(link, out):
    """Fetch the audio of a YouTube (or other yt-dlp supported) link as MP3; returns its path, named after the title."""
    if not is_link(link):
        raise UserError("That doesn't look like a link. Paste the full address, e.g. https://www.youtube.com/watch?v=…")
    done = subprocess.run(
        ["yt-dlp", "--no-playlist", "--no-progress", "-x", "--audio-format", "mp3",
         "--match-filter", f"duration <= {MAX_MINUTES * 60}", "--max-filesize", "200M",
         "-o", str(out / "%(title).120B.%(ext)s"), "--print", "after_move:filepath", "--", link.strip()],
        capture_output=True, text=True, timeout=900)
    path = done.stdout.strip().splitlines()[-1] if done.stdout.strip() else ""
    if done.returncode or not Path(path).is_file():
        reason = (done.stderr.strip().splitlines() or ["the video was skipped"])[-1]
        if not path and not done.returncode:
            reason = f"the video is longer than {MAX_MINUTES} minutes"
        raise UserError(f"Couldn't get the audio from that link: {reason}")
    return path


def probe(path):
    """Audio facts for the file chip; raises UserError when the file isn't audio or is too long."""
    done = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries",
                           "stream=channels,sample_rate:format=duration", "-of", "json", str(path)],
                          capture_output=True, text=True, timeout=60)
    info = json.loads(done.stdout or "{}")
    if done.returncode or not info.get("streams"):
        raise UserError("That file doesn't contain audio we can read.")
    duration = float(info.get("format", {}).get("duration") or 0)
    if duration > MAX_MINUTES * 60:
        raise UserError(f"That recording is longer than {MAX_MINUTES} minutes. Trim it first.")
    st = info["streams"][0]
    return {"duration": duration, "channels": st.get("channels"), "sample_rate": int(st.get("sample_rate") or 0)}


STAGES = ["Loading audio", "Hearing the notes", "Finding the beat", "Writing the score",
          "Rendering notation", "Making playback audio"]
STAGE_WEIGHT = [0.05, 0.5, 0.12, 0.1, 0.15, 0.08]  # rough share of the total time, for the overall bar


def transcribe(source, engine="ByteDance", start=0.0, end=None, title=None, progress=lambda stage, detail=None, **data: None):
    """Audio file (optionally just start..end seconds) -> score, player and downloads.

    progress(i) starts stage i of STAGES; progress(i, detail, **data) adds what that stage found
    (data: roll, hands, preview) for the processing page.
    """
    out = Path(tempfile.mkdtemp(prefix="piano-", dir=WORK))
    audio = str(source)
    progress(0)
    if start > 0 or end:
        audio = str(out / "section.wav")
        subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-ss", str(start)] + (["-to", str(end)] if end else [])
                       + ["-i", str(source), audio], check=True, capture_output=True, timeout=600)
    y, _ = librosa.load(audio, sr=sample_rate, mono=True)
    progress(0, f"{fmt_time(len(y) / sample_rate)} of audio" + (" (selected section)" if audio != str(source) else ""))
    progress(1)
    raw_midi = out / "performance.mid"
    if engine == "Transkun":
        events, pedals = transkun(audio, raw_midi)
    else:
        result = bytedance().transcribe(y, str(raw_midi))
        events = result["est_note_events"]
        pedals = [(p["onset_time"], p["offset_time"]) for p in result["est_pedal_events"]]
    if not len(events):
        raise UserError("No piano notes were found in this recording.")
    roll = [[round(float(e["onset_time"]), 2), round(float(e["offset_time"]), 2), int(e["midi_note"])] for e in events]  # plain floats: numpy ones break JSON
    progress(1, f"{len(events)} notes found", roll=roll, length=round(len(y) / sample_rate, 2))
    progress(2)
    global BEATS
    if BEATS is None:
        BEATS = File2Beats(checkpoint_path="final0", device="cpu", dbn=False)
    beats, downbeats = BEATS(audio)
    if len(beats) < 2:
        beats, downbeats = np.arange(0, len(y) / sample_rate + 0.5, 0.5), []  # no beat found: 120 BPM, 4/4
    even = fill_bars(beats, downbeats)
    progress(2, f"{meter_from(even, downbeats)[0]}/4 time · ♩ = {round(60 / beat_step(even))} · {len(pedals)} pedal presses")
    progress(3)
    score, k, bpm, hand_of, timing = to_score(events, beats, downbeats, pedals)
    meter_text = score.parts[0].recurse().getElementsByClass(meter.TimeSignature).first().ratioString
    key_text = f"{k.tonic.name.replace('-', '♭')} {k.mode}"
    score.insert(0, metadata.Metadata(title=title or Path(source).stem))
    xml = Path(score.write("musicxml", fp=out / "score.musicxml"))
    progress(3, f"Right hand {hand_of.count('r')} notes · left hand {hand_of.count('l')} notes · {key_text}",
             hands="".join(hand_of), key=key_text, meter=meter_text)
    played = engrave_and_voice(xml, out, progress, 4)
    downloads = played["downloads"] + [("Performance MIDI", raw_midi)]
    return {"engine": engine, "notes": len(events), "bpm": round(bpm), "meter": meter_text,
            "key": key_text, "title": title or Path(source).stem, "score": out.name,
            "player": played["player"],
            "studio": {**played["studio"], "original": files_url(audio), "timing": timing,
                       "bpm": round(bpm), "per_bar": int(meter_text.split("/")[0])},
            "downloads": [{"label": label, "url": files_url(p), "name": p.name} for label, p in downloads]}


def engrave_and_voice(xml, out, progress, stage):
    """MusicXML -> engraved pages, PDF, per-hand audio and falling notes for the Practice Studio.

    Shared by audio conversions and uploaded sheets; reports stages `stage` and `stage + 1`.
    """
    progress(stage)
    pdf, midi = out / "score.pdf", out / "score_two_hands.mid"
    pages, notes, bars = render(xml, pdf, midi)
    progress(stage, f"{len(pages)} page{'s' * (len(pages) != 1)}", preview=pages[0])
    progress(stage + 1)
    mp3 = out / "score_piano.mp3"
    synth((midi, mp3))
    hand_audio, waterfall, hands = {}, [], split_hands(midi, out)
    synth(*((path, out / f"score_{hand}.mp3") for hand, path in hands.items()))  # one length: Studio's clock is the right hand
    for hand, path in hands.items():
        hand_audio[hand] = out / f"score_{hand}.mp3"
        waterfall += [[round(n.start, 3), round(n.end, 3), n.pitch, hand[0]]
                      for inst in pretty_midi.PrettyMIDI(str(path)).instruments for n in inst.notes]
    progress(stage + 1, f"{fmt_time(max((e for _, e in notes.values()), default=0) / 1000)} of score audio")
    return {"player": player_html(pages, notes), "pages": len(pages),
            "studio": {"rh": files_url(hand_audio["rh"]), "lh": files_url(hand_audio["lh"]),
                       "notes": sorted(waterfall), "bars": [b / 1000 for b in bars],
                       "duration": max([n[1] for n in waterfall] + [0])},
            "downloads": [("PDF", pdf), ("MusicXML", xml), ("Two-hand MIDI", midi), ("Score audio (MP3)", mp3)]}


def synth(*pairs):
    """(MIDI, MP3) pairs -> MP3s with the piano soundfont, each padded with silence to the longest."""
    wavs = [mp3.with_suffix(".wav") for _, mp3 in pairs]
    for (midi, _), wav in zip(pairs, wavs):
        subprocess.run(["fluidsynth", "-ni", "-q", "-g", "0.8", "-r", "44100", "-F", str(wav), SOUNDFONT, str(midi)],
                       check=True, capture_output=True, timeout=600)
    seconds = max(wave.open(str(wav)).getnframes() / 44100 for wav in wavs)
    for (_, mp3), wav in zip(pairs, wavs):
        subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", str(wav), "-af", f"apad=whole_dur={seconds}",
                        "-q:a", "3", str(mp3)], check=True, capture_output=True, timeout=600)
        wav.unlink()


def split_hands(midi, out):
    """Verovio's MIDI has a tempo track then one track per staff (right hand, left hand) -> one MIDI per hand."""
    full = mido.MidiFile(str(midi))
    paths = {}
    for hand, track in (("rh", 1), ("lh", 2)):
        one = mido.MidiFile(ticks_per_beat=full.ticks_per_beat)
        one.tracks = [full.tracks[0]] + ([full.tracks[track]] if track < len(full.tracks) else [])
        paths[hand] = out / f"score_{hand}.mid"
        one.save(str(paths[hand]))
    return paths


def fmt_time(seconds):
    return f"{int(seconds // 60)}:{int(seconds % 60):02d}"


# ---------------------------------------------------------------- web app

app = FastAPI(title="Piano to Score")
app.mount("/files", StaticFiles(directory=WORK), name="files")
app.mount("/assets", StaticFiles(directory=Path(__file__).parent / "web"), name="assets")
SONGS = Path(__file__).parent / "songs"
SONGS.mkdir(exist_ok=True)
app.mount("/songs", StaticFiles(directory=SONGS), name="songs")
SOURCES = {}  # source id -> (audio path, title)
SHEETS = {}  # source id -> (PDF path, title)
JOBS = {}  # job id -> {"state", "progress", "stage", "result" | "error"}
RUN_LOCK = threading.Lock()  # ponytail: one conversion at a time (CPU-bound); a queue view if several users share it

sweep_work()


@app.get("/")
def index():
    return FileResponse(Path(__file__).parent / "web" / "index.html")


@app.post("/api/source")
async def add_source(file: UploadFile | None = None, link: str = Form("")):
    """Upload a file or fetch a link -> source id plus facts for the file chip and waveform."""
    sweep_work()
    folder = Path(tempfile.mkdtemp(prefix="src-", dir=WORK))
    try:
        if link.strip():
            path = Path(await run_in_threadpool(download, link, folder))
            title = path.stem
        elif file is not None and file.filename:
            ext = Path(file.filename).suffix.lower()
            if ext not in AUDIO_TYPES:
                raise UserError("Choose an audio file (MP3, WAV, M4A, FLAC or AIFF).")
            path, title, size = folder / f"source{ext}", Path(file.filename).stem, 0
            with open(path, "wb") as f:
                while chunk := await file.read(1 << 20):
                    size += len(chunk)
                    if size > 200 << 20:
                        raise UserError("That file is larger than 200 MB.")
                    f.write(chunk)
        else:
            raise UserError("Choose a recording or paste a link first.")
        info = await run_in_threadpool(probe, path)
    except UserError as e:
        shutil.rmtree(folder, ignore_errors=True)
        return JSONResponse({"error": str(e)}, status_code=400)
    except BaseException:
        shutil.rmtree(folder, ignore_errors=True)
        raise
    SOURCES[folder.name] = (path, title)
    return {"id": folder.name, "title": title, "url": files_url(path), **info}


class ConvertRequest(BaseModel):
    source: str
    engine: str = "ByteDance"
    start: float = 0.0
    end: float | None = None


class Cancelled(Exception):
    pass


@app.get("/api/sheets/setup")
def sheet_setup():
    return {"ready": audiveris_command() is not None, "homr": homr_command() is not None, "ai": ai_model() is not None,
            "clean": tracer_command() is not None}


MUSICXML_TYPES = {".musicxml", ".xml", ".mxl"}


def musicxml_source(upload, target):
    """An uploaded MusicXML file (.musicxml/.xml, or compressed .mxl) as plain MusicXML."""
    try:
        if upload.suffix.lower() == ".mxl":
            with zipfile.ZipFile(upload) as archive:
                container = archive.read("META-INF/container.xml").decode()
                data = archive.read(re.search(r'full-path="([^"]+)"', container)[1])
        else:
            data = upload.read_bytes()
        root = ET.fromstring(data)
    except (zipfile.BadZipFile, KeyError, TypeError, ET.ParseError) as exc:
        raise SheetError("That MusicXML file could not be read. Export it again from your notation app.") from exc
    if root.tag != "score-partwise":
        raise SheetError("Only part-wise MusicXML is supported (the usual export from MuseScore, Finale, Sibelius, Dorico).")
    if not any(True for _ in root.iter("note")):
        raise SheetError("That MusicXML file has no notes.")
    target.write_bytes(data)
    return target


@app.post("/api/sheets/source")
async def add_sheet(file: UploadFile):
    sweep_work()
    folder = Path(tempfile.mkdtemp(prefix="sheet-", dir=WORK))
    try:
        ext = Path(file.filename or "").suffix.lower()
        if ext != ".pdf" and ext not in IMAGE_TYPES and ext not in MUSICXML_TYPES:
            raise SheetError("Choose a piano sheet as a PDF, an image (PNG, JPG, WEBP, TIFF) or MusicXML (.musicxml, .mxl).")
        path, size = folder / f"upload{ext}", 0
        with path.open("wb") as dest:
            while chunk := await file.read(1 << 20):
                size += len(chunk)
                if size > 50 << 20:
                    raise SheetError("That file is larger than 50 MB.")
                dest.write(chunk)
        if ext in MUSICXML_TYPES:  # exact notes: no recognition needed
            path = await run_in_threadpool(musicxml_source, path, folder / "source.musicxml")
            info = {"pages": 0, "kind": "musicxml"}
        elif ext in IMAGE_TYPES:  # photos and scans become a one-page PDF; every feature then applies
            await run_in_threadpool(image_to_pdf, path, folder / "source.pdf")
            path = folder / "source.pdf"
        else:
            path = path.rename(folder / "source.pdf")
        if ext not in MUSICXML_TYPES:
            info = {**await run_in_threadpool(pdf_info, path), "kind": "pdf"}
    except SheetError as exc:
        shutil.rmtree(folder, ignore_errors=True)
        return JSONResponse({"error": str(exc)}, status_code=400)
    except BaseException:
        shutil.rmtree(folder, ignore_errors=True)
        raise
    title = Path(file.filename).stem
    SHEETS[folder.name] = (path, title)
    return {"id": folder.name, "title": title, "url": files_url(path), **info}


# ---------------------------------------------------------------- song library
# songs/<slug>/: song.json (title, composer, ...), one score (.musicxml, .mxl or .mid), optionally a .pdf

SONG_TYPES = (".musicxml", ".mxl", ".mid")


def library():
    """slug -> (song.json facts, score file, PDF or None) for every complete song folder."""
    songs = {}
    for folder in sorted(SONGS.iterdir()) if SONGS.is_dir() else []:
        scores = [f for ext in SONG_TYPES for f in sorted(folder.glob(f"*{ext}"))]
        if (folder / "song.json").is_file() and scores:
            songs[folder.name] = (json.loads((folder / "song.json").read_text()), scores[0],
                                  next(iter(sorted(folder.glob("*.pdf"))), None))
    return songs


def song_key(text):
    """song.json "key", e.g. "C# minor" or "Db major" -> music21 Key."""
    tonic, mode = text.split()
    return key.Key(tonic[0] + tonic[1:].replace("b", "-").replace("♭", "-").replace("♯", "#"), mode)


def midi_musicxml(midi, target, title, facts=None):
    """A score-exact MIDI (e.g. one engraved by LilyPond) as MusicXML; triplets survive the quantizing.
    song.json "key" names the opening key (a MIDI's mode is often missing or wrong) and "bpm"
    the opening tempo in ♩ per minute (LilyPond MIDIs default to 60); later changes are kept."""
    from music21 import converter
    facts = facts or {}
    score = converter.parse(str(midi), quarterLengthDivisors=(4, 3))
    score.metadata = metadata.Metadata(title=title, movementName=title)  # else "Music21 Fragment"
    opening = song_key(facts["key"]) if facts.get("key") else None
    for part in score.parts:  # MIDI track names ("upper", "lower") would label the staves
        part.partName = part.partAbbreviation = None
        for inst in part.recurse().getElementsByClass(instrument.Instrument):
            inst.partName = inst.instrumentName = inst.partAbbreviation = inst.instrumentAbbreviation = None
        first_bar = part.getElementsByClass(stream.Measure).first()
        if first_bar is None:
            continue
        if opening:
            signature = first_bar.getElementsByClass(key.KeySignature).getElementsByOffset(0).first()
            if signature is None:
                first_bar.insert(0, copy.deepcopy(opening))
            else:
                if signature.sharps != opening.sharps:
                    raise SheetError(f'song.json key "{facts["key"]}" does not match the file\'s key signature.')
                first_bar.replace(signature, copy.deepcopy(opening))
        if facts.get("bpm"):
            mark = part.recurse().getElementsByClass(tempo.MetronomeMark).first()
            if mark is not None and mark.getOffsetInHierarchy(part) == 0:  # not a later mark at its bar's start
                mark.activeSite.remove(mark)
            first_bar.insert(0, tempo.MetronomeMark(number=facts["bpm"]))
    score.write("musicxml", fp=target)
    return target


@app.get("/api/library")
def list_songs():
    return [{"id": slug, **facts, "pdf": f"/songs/{slug}/{pdf.name}" if pdf else None}
            for slug, (facts, _, pdf) in library().items()]


@app.post("/api/library/{slug}")
async def open_song(slug: str):
    """A library song as a MusicXML sheet source; /api/sheets/play then opens it in the Studio."""
    song = library().get(slug)  # only listed folders: the slug never reaches the file system unchecked
    if song is None:
        return JSONResponse({"error": "That song is not in the library."}, status_code=404)
    facts, score, _ = song
    folder = Path(tempfile.mkdtemp(prefix="sheet-", dir=WORK))
    target = folder / "source.musicxml"
    try:
        if score.suffix == ".mid":
            await run_in_threadpool(midi_musicxml, score, target, facts["title"], facts)
        else:
            await run_in_threadpool(musicxml_source, score, target)
    except SheetError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    SHEETS[folder.name] = (target, facts["title"])
    return {"id": folder.name, "title": facts["title"], "url": files_url(target), "pages": 0, "kind": "musicxml"}


class LabelRequest(BaseModel):
    source: str
    naming: str = "letters"
    show_names: bool = True
    color_notes: bool = False
    font: str = "sans"
    label_color: str = "auto"
    note_colors: dict[str, str] | None = None
    method: str = "vector"


@app.post("/api/sheets/label")
def label_sheet(req: LabelRequest):
    source = SHEETS.get(req.source)
    if source is None:
        return JSONResponse({"error": "Upload a sheet PDF to label it."}, status_code=400)
    if req.naming not in NAMING:
        return JSONResponse({"error": "Choose letter names or fixed-Do solfège."}, status_code=400)
    try:
        style = validate_style(req.show_names, req.color_notes, req.font, req.label_color, req.note_colors)
    except SheetError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    if req.method not in ("vector", "ai"):
        return JSONResponse({"error": "Choose the standard or AI coloring method."}, status_code=400)
    if req.method == "ai" and req.color_notes and not ai_model():
        return JSONResponse({"error": "Install the AI model to use AI coloring (see README.md)."}, status_code=503)
    if not audiveris_command():
        return JSONResponse({"error": "Install Audiveris to recognize PDFs (see README.md)."}, status_code=503)
    path, title = source
    if path.suffix == ".musicxml":
        return JSONResponse({"error": "This works on a PDF page. For MusicXML, use Play in Practice Studio "
                                      "(note names and colors are there)."}, status_code=400)

    def work(step):
        step(0)
        info = pdf_info(path)
        step(1)
        recognition, scores = sheet_recognition(path, step)
        step(2)
        out = Path(tempfile.mkdtemp(prefix="labels-", dir=WORK))
        books = sorted({book for score in scores for book in score.parent.glob("*.omr")})
        if len(books) != 1:
            raise SheetError("The original note positions are missing. Upload the sheet again to recognize it.")
        skipped = []
        positions = note_positions(books[0], info["pages"], skipped)
        pdf = out / "labeled.pdf"
        # Oversized pages (e.g. 1 px = 1 pt exports) come back at A4, the same copy Audiveris
        # read; normal PDFs are labeled as uploaded. Positions are page-relative either way.
        sheet = recognition_copy(path, recognition)
        count = annotate_pdf(sheet, pdf, positions, req.naming, **style, method=req.method,
                             progress=lambda detail: step(2, detail))
        step(3)
        previews = pdf_previews(pdf, out)
        player = "".join(f'<div class="follow-page"><img src="{files_url(image)}" '
                         f'alt="Labeled sheet, page {i}" loading="lazy"/></div>'
                         for i, image in enumerate(previews, 1))
        return {"title": title, "naming": req.naming, "pages": info["pages"], "notes": count, "skipped": skipped[0],
                "resized": sheet != path,
                "style": style, "method": req.method,
                "player": player,
                "downloads": [{"label": "Labeled PDF", "url": files_url(pdf), "name": pdf.name}]}

    return start_job(work, SHEET_STAGES, [0.05, 0.7, 0.2, 0.05],
                     "PDF labeling failed. Try a clearer scan or fewer pages.")


class SheetRequest(BaseModel):
    source: str
    engine: str = "audiveris"  # or "homr" (Play in Practice Studio only)


def sheet_recognition(path, step):
    """Audiveris's output for an uploaded sheet, cached beside it: restyling labels and
    playing the sheet in the Studio reuse one recognition. Reports progress on stage 1."""
    recognition = path.parent / "recognized"
    recognition.mkdir(exist_ok=True)
    marker = recognition / f"complete-v{RECOGNITION_VERSION}.json"  # read again when settings change
    if marker.is_file():
        return recognition, pick_reading(path, [recognition / name for name in json.loads(marker.read_text())], recognition)
    scores = recognize(path, recognition, lambda detail: step(1, detail))
    marker.write_text(json.dumps([s.relative_to(recognition).as_posix() for s in scores]))
    return recognition, pick_reading(path, scores, recognition)


def pick_reading(pdf, scores, folder):
    """Audiveris's main reading (with grace notes), or the plain one recognize() also made when
    many bars looked broken, if that one has clearly fewer broken bars after the app's own fixes
    (Bach's Prelude in C and Debussy's Arabesque read better without grace-note detection)."""
    alternative = Path(folder) / "alternative.json"
    if not alternative.is_file():
        return scores
    readings = [scores, [Path(folder) / name for name in json.loads(alternative.read_text())]]
    broken = []
    with tempfile.TemporaryDirectory() as tmp:
        for k, reading in enumerate(readings):
            books = sorted(reading[0].parent.glob("*.omr"))
            placed = place_symbols(music_symbols(pdf) + tuplet_marks(pdf), books[0]) if books else []
            broken.append(broken_bars(sheet_musicxml(reading[0], Path(tmp) / f"{k}.musicxml", placed))[0])
    return readings[1] if broken[1] <= broken[0] - CLEARLY_FEWER else readings[0]


def prepare_audiveris_score(pdf, scores, output):
    """Repair the recognized score for Studio playback and the accuracy benchmark."""
    if len(scores) != 1:  # ponytail: multi-movement books; join them if such sheets turn up
        raise SheetError("This sheet was recognized as several separate pieces. Upload one piece at a time.")
    reading = scores[0]
    book = next(iter(sorted(reading.parent.glob("*.omr"))), None)
    grid = omr_grid(book) if book else pdf_grid(pdf)
    placed, clefs = (), ((), ())
    if book:
        placed = place_symbols(music_symbols(pdf) + tuplet_marks(pdf), book)
        clefs = (clef_bars(omr_clefs(book), grid), clef_bars(printed_clefs(pdf), grid))
    xml = sheet_musicxml(reading, output, placed, sheet_tempos(pdf, grid), clefs)
    return xml, grid


def sheet_musicxml(mxl, xml, placed=(), tempos=(), clefs=((), ())):
    """Unpack Audiveris's compressed .mxl, repair what Verovio can't read and add tempo steps.
    (Rewriting it through music21 fails on recognized scores whose voices don't line up.)"""
    with zipfile.ZipFile(mxl) as archive:
        root = re.search(r'full-path="([^"]+)"', archive.read("META-INF/container.xml").decode())[1]
        score = ET.fromstring(archive.read(root))
    fix_zero_divisions(score)  # first: every repair below divides by divisions
    restore_dropped_bars(score)  # before anything counts bars: tempo marks and pedals go by bar index
    apply_clefs(score, *clefs)  # (read, printed): see apply_clefs
    fix_chord_beams(score)
    mark_symbols(score, placed)  # before duplets: symbols are placed at the recognized onsets
    apply_tuplets(score, placed)
    unmarked_triplets(score)  # before re-timing: the voices it fixes become trusted anchors
    retime_voices(score)  # after tuplets: their voices now fill the bar and can be trusted
    set_tempos(score, tempos)
    tempo_from_words(score)
    ET.ElementTree(score).write(xml, encoding="UTF-8", xml_declaration=True)
    return xml


STEPS = "CDEFGAB"
MIDDLE_LINE = {"G": 4 * 7 + 6, "F": 3 * 7 + 1}  # B4 and D3: the note on a staff's middle line
CLEF_LINE = {"G": "2", "F": "4"}
ACCIDENTALS = {"sharp": 1, "flat": -1, "natural": 0, "double-sharp": 2, "sharp-sharp": 2, "flat-flat": -2}


def apply_clefs(root, read, printed):
    """Notes moved from the clefs Audiveris read them with to the clefs on the sheet, both as
    sheet_labels.clef_bars [(bar, staff, sign, octaves)]. Audiveris can miss a clef (it then reads
    the staff as treble) or the "8" above one: Once upon a December's left hand came out a sixth
    or an octave off for 47 bars. A note moves by the staff steps between the two clefs; its sharp
    or flat comes from its own accidental, an earlier one in the bar, or the key. The score's clefs
    are set to the sheet's (MusicXML pitches sound as written; the "8" is for display).
    Returns how many notes moved."""
    # ponytail: a clef change mid-bar counts from the bar's start (see #11)
    if not printed:
        return 0
    changes = {}
    for kind, clefs in (("read", read), ("printed", printed)):
        for bar, staff, sign, octaves in clefs:
            changes.setdefault(bar, {}).setdefault(str(staff), {})[kind] = (sign, octaves)
    position = lambda clef: MIDDLE_LINE[clef[0]] + 7 * clef[1]
    moved = 0
    for part in root.findall("part"):
        staff_count = max((int(s.text) for s in part.iter("staves")), default=1)
        staves = {str(i) for i in range(1, staff_count + 1)}
        staves.update(s.text for s in part.iter("staff"))
        now, fifths = {}, 0  # per staff: {"read": clef, "printed": clef}
        for i, measure in enumerate(part.findall("measure")):
            changed = []
            for staff, clefs in changes.get(i, {}).items():
                state = now.setdefault(staff, {})
                if "printed" in clefs and clefs["printed"] != state.get("printed"):
                    changed.append(staff)
                state.update(clefs)
            fifths = int(measure.findtext("attributes/key/fifths") or fifths)
            keyed = {step: (1 if fifths > 0 else -1) for step in ("FCGDAEB"[:fifths] if fifths > 0 else "BEADGCF"[:-fifths])}
            existing = list(measure.iter("clef"))
            missing = staves.intersection(changed) - {clef.get("number", "1") for clef in existing}
            if missing:
                attributes = measure.find("attributes")
                if attributes is None:
                    attributes = ET.Element("attributes")
                    lead = next((j for j, el in enumerate(measure) if el.tag not in ("print", "barline")), len(measure))
                    measure.insert(lead, attributes)
                # MusicXML orders clefs before staff details, transpositions and measure styles.
                end = next((j for j, el in enumerate(attributes)
                            if el.tag in ("staff-details", "transpose", "for-part", "directive", "measure-style")), len(attributes))
                for j, staff in enumerate(sorted(missing, key=int), end):
                    clef = ET.Element("clef", number=staff)
                    attributes.insert(j, clef)
                    existing.append(clef)
            for clef in existing:
                state = now.get(clef.get("number", "1"), {})
                if "printed" in state:
                    sign, octaves = state["printed"]
                    for child in list(clef):
                        clef.remove(child)
                    ET.SubElement(clef, "sign").text, ET.SubElement(clef, "line").text = sign, CLEF_LINE[sign]
                    if octaves:
                        ET.SubElement(clef, "clef-octave-change").text = str(octaves)
            in_bar = {}  # (step, octave) -> alter set by an accidental earlier in this bar
            for note in measure.iter("note"):
                pitch, state = note.find("pitch"), now.get(note.findtext("staff") or "1", {})
                if pitch is None or "read" not in state or "printed" not in state:
                    continue
                shift = position(state["printed"]) - position(state["read"])
                if not shift:
                    continue
                d = int(pitch.findtext("octave")) * 7 + STEPS.index(pitch.findtext("step")) + shift
                step, octave = STEPS[d % 7], d // 7
                accidental = note.findtext("accidental")
                if accidental in ACCIDENTALS:
                    in_bar[(step, octave)] = alter = ACCIDENTALS[accidental]
                elif shift % 7 == 0:
                    alter = int(float(pitch.findtext("alter") or 0))
                else:
                    alter = in_bar.get((step, octave), keyed.get(step, 0))
                pitch.find("step").text, pitch.find("octave").text = step, str(octave)
                for old in pitch.findall("alter"):
                    pitch.remove(old)
                if alter:
                    pitch.insert(1, ET.Element("alter"))
                    pitch[1].text = str(alter)
                moved += 1
    return moved


def set_tempos(root, marks):
    """Tempo marks read from the PDF [(bar, ♩ per minute or tempo words)] into the first part:
    numbers as an invisible <sound tempo> (unless that bar already has one), words as text that
    tempo_from_words then plays. PDF words replace the reader's tempo words in matching measures."""
    parts = [part.findall("measure") for part in root.findall("part")]
    if not parts:
        return
    measures = parts[0]
    replaced = {bar for bar, value in marks if isinstance(value, str) and 0 <= bar < len(measures)}
    for part in parts:
        for bar in replaced:
            if bar < len(part):
                for words in part[bar].iter("words"):
                    if TEMPO_WORDS.search(words.text or ""):
                        words.text = ""
    for bar, value in marks:
        if not 0 <= bar < len(measures):
            continue
        measure, number = measures[bar], not isinstance(value, str)
        if number and any(t.get("tempo") for t in measure.iter("sound")):
            continue
        direction = ET.Element("direction", placement="above")
        ET.SubElement(ET.SubElement(direction, "direction-type"), "words").text = "" if number else value
        if number:
            ET.SubElement(direction, "sound", tempo=str(value))
        attributes = measure.findall("attributes")
        measure.insert(list(measure).index(attributes[-1]) + 1 if attributes else 0, direction)


def sheet_tempos(path, grid):
    """The sheet's tempo marks (numbers and words) on bars for set_tempos.
    Without a grid the opening metronome mark still sets the starting speed."""
    placed = tempo_bars(tempo_marks(path), grid)
    opening = metronome_mark(path)
    if opening and not any(not isinstance(v, str) for _, v in placed):
        placed.insert(0, (0, opening))
    return placed


RAMP = (0.92, 0.85, 0.78)  # rit./accel.: tempo factor over the next bars, until a new tempo word


def tempo_from_words(root):
    """Add invisible <sound tempo> steps for recognized tempo words, so playback follows
    "Allegretto", "rit.", "accel." and "a tempo" (Verovio plays only numeric tempos).
    Returns [(bar index, ♩ per minute)] that were set."""
    parts = root.findall("part")
    if not parts:
        return []
    bars = [list(part.findall("measure")) for part in parts]
    current = base = 120.0  # Verovio's default until a tempo is known
    ramp, changes = None, []
    for i, measure in enumerate(bars[0]):
        here = [m[i] for m in bars if i < len(m)]
        text = " ".join(w.text or "" for m in here for w in m.iter("words")).lower()
        given = [float(t.get("tempo")) for m in here for t in m.iter("sound") if t.get("tempo")]
        terms = [t for t in TEMPO_TERMS if re.search(rf"\b{t}\b", text)]
        if given:  # a real tempo number in the file wins
            current = base = given[0]; ramp = None
            continue
        target = None
        if terms:
            term = max(terms, key=len)
            shade = re.search(rf"\b(più|piu|meno)\s+{term}\b", text)
            if shade:  # "più lento": a step slower than now, not Lento itself; "meno" turns it around
                slower = (TEMPO_TERMS[term] < 100) == (shade[1] != "meno")  # lento, adagio: slow words
                base = round(current * (0.85 if slower else 1.15))
            else:
                base = TEMPO_TERMS[term]
            current = target = base; ramp = None
        elif re.search(BACK, text):
            current = target = base; ramp = None
        elif re.search(SLOWER, text) or re.search(FASTER, text):
            ramp = [f if re.search(SLOWER, text) else 2 - f for f in RAMP]
        if ramp:
            target = round(base * ramp.pop(0))
            current = target
            if not ramp:
                ramp = None
        if target is not None:
            sound = ET.Element("sound", tempo=str(round(target)))
            lead = 0  # after the bar's layout/clef/key/time settings, before its notes
            while lead < len(measure) and measure[lead].tag in ("print", "attributes", "barline"):
                lead += 1
            measure.insert(lead, sound)
            changes.append((i, round(target)))
    return changes


STEP_SEMITONES = {"C": 0, "D": 2, "E": 4, "F": 5, "G": 7, "A": 9, "B": 11}


def notes_at(measure, staff, onset):
    """Pitched, non-grace notes of one staff that start `onset` divisions into the bar."""
    cursor, start, found = 0, 0, []
    for el in measure:
        if el.tag in ("backup", "forward"):
            cursor += int(el.findtext("duration") or 0) * (-1 if el.tag == "backup" else 1)
        elif el.tag == "note" and el.find("grace") is None:
            if el.find("chord") is None:
                start = cursor
                cursor += int(el.findtext("duration") or 0)
            if el.find("rest") is None and int(el.findtext("staff") or 1) == staff and abs(start - onset) < 0.5:
                found.append(el)
    return found


def notations_of(note):
    return note.find("notations") if note.find("notations") is not None else ET.SubElement(note, "notations")


def mark_symbols(root, placed):
    """Write detected fermatas, trills and arpeggios (sheet_labels.place_symbols) onto their notes.
    Staff positions count top to bottom across parts (a part may hold two staves)."""
    staves, marked = [], 0
    for part in root.findall("part"):
        bars, divisions, count = [], 1, None
        for measure in part.findall("measure"):
            divisions = int(measure.findtext("attributes/divisions") or divisions)
            count = count or int(measure.findtext("attributes/staves") or 1)
            bars.append((measure, divisions))
        staves += [(bars, k) for k in range(1, (count or 1) + 1)]
    for item in placed:
        if item["kind"] == "tuplet":  # a rhythm fix, done by apply_tuplets
            continue
        for position in item["staves"]:
            if position >= len(staves) or item["bar"] >= len(staves[position][0]):
                continue
            bars, staff = staves[position]
            measure, divisions = bars[item["bar"]]
            notes = notes_at(measure, staff, item["quarter"] * divisions)
            if not notes:
                continue
            if item["kind"] == "fermata" and notes[0].find("notations/fermata") is None:
                ET.SubElement(notations_of(notes[0]), "fermata")
            elif item["kind"] == "trill":  # on the chord's top note
                pitch = lambda n: (int(n.findtext("pitch/octave") or 0) * 12 + STEP_SEMITONES.get(n.findtext("pitch/step"), 0)
                                   + float(n.findtext("pitch/alter") or 0))
                top = max(notes, key=pitch)
                ornaments = notations_of(top).find("ornaments")
                ET.SubElement(ornaments if ornaments is not None else ET.SubElement(notations_of(top), "ornaments"), "trill-mark")
            elif item["kind"] == "arpeggio":
                for note in notes:
                    ET.SubElement(notations_of(note), "arpeggiate")
            marked += 1
    return marked


def mark_pedals(root, pedals):
    """Pedal spans [(down, up)] in bars (sheet_labels.pedal_spans) as <pedal> marks under the lowest
    staff, replacing any the reader found, so Verovio draws and plays them. Within a bar a mark goes
    by note order: down at or before its spot, up at the next note (or the bar's end)."""
    parts = root.findall("part")
    if not parts or not pedals:
        return
    part = parts[-1]  # ponytail: the lowest part only; piano sheets put both staves in one part
    for measure in part.findall("measure"):
        for d in [d for d in measure.findall("direction") if d.find("direction-type/pedal") is not None]:
            measure.remove(d)
    measures = part.findall("measure")
    staff = str(max((int(s.text) for s in part.iter("staves")), default=1))

    def starts(measure):  # first element of each note onset in the bar, in onset order
        cursor, seen = 0, {}
        for i, el in enumerate(measure):
            if el.tag in ("backup", "forward"):
                cursor += int(el.findtext("duration") or 0) * (-1 if el.tag == "backup" else 1)
            elif el.tag == "note" and el.find("grace") is None and el.find("chord") is None:
                if el.find("rest") is None:
                    seen.setdefault(cursor, el)
                cursor += int(el.findtext("duration") or 0)
        return [seen[t] for t in sorted(seen)]

    def spot(position, up):  # -> (bar, note to go before, or None for the bar's end)
        b = min(int(position), len(measures))
        if b == len(measures):
            return b - 1, None
        here = starts(measures[b])
        k = (position - b) * len(here)
        k = math.ceil(k - 1e-9) if up else math.floor(k + 1e-9)
        return b, here[k] if k < len(here) else None

    marks = []
    for down, up in pedals:
        at = spot(down, False)
        if marks and marks[-1] == (at, "stop"):
            marks[-1] = (at, "change")
        else:
            marks.append((at, "start"))
        marks.append((spot(up, True), "stop"))
    for (b, before), kind in marks:
        direction = ET.Element("direction", placement="below")
        ET.SubElement(ET.SubElement(direction, "direction-type"), "pedal", type=kind, line="yes")
        ET.SubElement(direction, "staff").text = staff
        measure = measures[b]
        measure.insert(list(measure).index(before) if before is not None else len(measure), direction)


def voice_events(measure, staff, divisions):
    """{voice: [(onset quarters, duration quarters, [note elements incl. chord mates])]} for one staff."""
    voices, cursor = {}, 0
    for el in measure:
        if el.tag in ("backup", "forward"):
            cursor += int(el.findtext("duration") or 0) * (-1 if el.tag == "backup" else 1)
        elif el.tag == "note" and el.find("grace") is None and int(el.findtext("staff") or 1) == staff:
            events = voices.setdefault(el.findtext("voice") or "1", [])
            if el.find("chord") is not None and events:
                events[-1][2].append(el)
            else:
                duration = int(el.findtext("duration") or 0)
                events.append((cursor / divisions, duration / divisions, [el]))
                cursor += duration
        elif el.tag == "note" and el.find("chord") is None and el.find("grace") is None:
            cursor += int(el.findtext("duration") or 0)
    return voices


TUPLET_REACH = {2: 40, 6: 60}  # page pixels between a "2"/"6" and the middle of its notes
WRITTEN = {"whole": 4, "half": 2, "quarter": 1, "eighth": 0.5, "16th": 0.25, "32nd": 0.125}


def written_length(note):
    """A note's printed length in quarters (type and dots), whatever its duration says."""
    value = WRITTEN.get(note.findtext("type"))
    return value * (2 - 0.5 ** len(note.findall("dot"))) if value else None


def apply_tuplets(root, placed):
    """Notes 1.5x their written length in compound meters (6/8, 9/8, 12/8): a "2" over two notes
    (two in the time of three) or a "6" over six (six in the time of nine). Audiveris misses
    them or reads a "6" as 6:4, so the bar comes out short. Each printed mark is matched to the
    consecutive notes of a voice it is centered on, on the staff whose voice still lacks exactly
    that time; then, for scans without readable marks, Audiveris's own 6:4 eighth groups that
    leave their voice short get the same fix. Matched notes get 1.5x their written length and a
    matching tuplet ratio (Verovio plays durations from it). Returns the number of groups fixed."""
    staves = []
    for part in root.findall("part"):
        bars, divisions, count, meter, compound = [], 1, None, 4.0, False
        for measure in part.findall("measure"):
            divisions = int(measure.findtext("attributes/divisions") or divisions)
            count = count or int(measure.findtext("attributes/staves") or 1)
            if measure.find("attributes/time/beats") is not None:
                beats, unit = int(measure.findtext("attributes/time/beats")), int(measure.findtext("attributes/time/beat-type"))
                meter, compound = beats * 4 / unit, unit == 8 and beats % 3 == 0
            bars.append((measure, divisions, meter, compound))
        staves += [(part, bars, k) for k in range(1, (count or 1) + 1)]
    chosen, missing = [], {}  # missing: time a voice still lacks before reaching the bar line
    used = set()

    def gain(events):
        return sum((written_length(e[2][0]) or 0) * 1.5 - e[1] for e in events)

    def take(key, events, part, measure, count):
        notes = [n for e in events for n in e[2]]
        if used & {id(n) for n in notes} or any(written_length(e[2][0]) is None for e in events):
            return False
        g = gain(events)
        if g <= 1e-6 or missing[key] < g - 1e-6:
            return False
        missing[key] -= g
        used.update(id(n) for n in notes)
        chosen.append((part, measure, events, count, count * 3 // 2))
        return True

    def voices(position, bar):
        part, bars, staff = staves[position]
        measure, divisions, meter, compound = bars[bar]
        if not compound:
            return
        for voice, events in voice_events(measure, staff, divisions).items():
            key = (id(measure), staff, voice)
            missing.setdefault(key, meter - max(o + l for o, l, _ in events))
            yield key, events, part, measure

    for d in [d for d in placed if d["kind"] == "tuplet"]:
        x_of, n = {quarter: x for x, quarter in d["slots"]}, d["count"]
        candidates = []
        for position in {d["staves"][0], d["staves"][0] - 1, d["staves"][0] + 1}:
            if 0 <= position < len(staves) and d["bar"] < len(staves[position][1]):
                for key, events, part, measure in voices(position, d["bar"]):
                    for i in range(len(events) - n + 1):
                        group = events[i:i + n]
                        if all(e[0] in x_of for e in group) and len({e[2][0].findtext("type") for e in group}) == 1:
                            distance = abs((x_of[group[0][0]] + x_of[group[-1][0]]) / 2 - d["x"])
                            if distance <= TUPLET_REACH[n]:
                                candidates.append((distance, key, group, part, measure))
        for distance, key, group, part, measure in sorted(candidates, key=lambda c: c[0]):
            if take(key, group, part, measure, n):
                break
    for position in range(len(staves)):  # no readable mark: Audiveris's 6:4 eighth groups
        for bar in range(len(staves[position][1])):
            for key, events, part, measure in voices(position, bar):
                run = []
                for e in events + [None]:
                    lead = e and e[2][0]
                    if lead is not None and lead.findtext("time-modification/actual-notes") == "6" \
                            and lead.findtext("time-modification/normal-notes") == "4" and lead.findtext("type") == "eighth":
                        run.append(e)
                        continue
                    if len(run) == 6:
                        take(key, run, part, measure, 6)
                    run = []
    write_tuplets(chosen)
    return len(chosen)


ALIGN = 6  # tenths: notes this close horizontally are played together
RATIOS = {1.0: None, 1.5: (2, 3), 0.75: (4, 3), 2 / 3: (3, 2), 4 / 3: (3, 4)}  # played / written -> tuplet


def retime_voices(root):
    """Re-time voices that don't fit their bar from where their notes sit on the page: notes
    stacked vertically are played together. Voices that fill the bar exactly are trusted and
    give a page position -> time map; a voice whose every note lines up with a trusted note
    (within ALIGN) but whose timing disagrees is rebuilt from those times, each note lasting
    until the voice's next one. Only standard ratios to the printed length are accepted (they
    become the tuplet ratio Verovio plays); anything else is left alone. Returns voices fixed."""
    fixed = 0
    for part in root.findall("part"):
        divisions, meter, count = 1, 4.0, 1
        for measure in part.findall("measure"):
            divisions = int(measure.findtext("attributes/divisions") or divisions)
            count = int(measure.findtext("attributes/staves") or count)
            if measure.find("attributes/time/beats") is not None:
                meter = int(measure.findtext("attributes/time/beats")) * 4 / int(measure.findtext("attributes/time/beat-type"))
            voices = {(staff, v): events for staff in range(1, count + 1)
                      for v, events in voice_events(measure, staff, divisions).items()}
            fits = lambda events: (abs(events[0][0]) < 1e-6 and abs(events[-1][0] + events[-1][1] - meter) < 1e-6
                                   and all(abs(a[0] + a[1] - b[0]) < 1e-6 for a, b in zip(events, events[1:])))
            trusted = {}  # page x -> time
            for events in voices.values():
                if fits(events):
                    for onset, _, notes in events:
                        x = float(notes[0].get("default-x", "nan"))
                        if x == x:
                            trusted.setdefault(round(x), set()).add(round(onset, 6))
            if not trusted or any(len(times) > 1 for times in trusted.values()):
                continue  # nothing to trust, or trusted voices disagree
            points = sorted((x, next(iter(times))) for x, times in trusted.items())
            for key, events in voices.items():
                if fits(events):
                    continue
                times = []
                for onset, _, notes in events:
                    x = float(notes[0].get("default-x", "nan"))
                    near = [t for px, t in points if abs(px - x) <= ALIGN] if x == x else []
                    times.append(near[0] if near else None)
                if None in times or any(b <= a for a, b in zip(times, times[1:])):
                    continue
                if all(abs(t - e[0]) < 1e-6 for t, e in zip(times, events)) and events[-1][0] + events[-1][1] <= meter + 1e-6:
                    continue  # already right
                lengths, ok = [], True
                for i, (t, (_, _, notes)) in enumerate(zip(times, events)):
                    written = written_length(notes[0])
                    if written is None:
                        ok = False; break
                    room = (times[i + 1] if i + 1 < len(times) else meter) - t
                    if i + 1 == len(times):  # the last note: as printed, or stretched like a tuplet
                        room = min(room, written * 1.5) if room >= written - 1e-6 else room
                    ratio = next((r for r in RATIOS if abs(room / written - r) < 1e-6), None)
                    if ratio is None:
                        ok = False; break
                    lengths.append((written * ratio, RATIOS[ratio]))
                if ok:
                    rebuild_voice(measure, events, times, lengths, divisions)
                    fixed += 1
    return fixed


def rebuild_voice(measure, events, times, lengths, divisions):
    """Rewrite one voice's stretch of a bar: forward to each note's time, set its length and
    tuplet ratio, and make the following backup rewind to the bar line again."""
    notes = [n for e in events for n in e[2]]
    children = list(measure)
    first, last = children.index(notes[0]), children.index(notes[-1])
    while first > 0 and children[first - 1].tag == "forward":  # the voice's own lead-in
        first -= 1
    for el in children[first:last + 1]:
        if el.tag in ("forward", "note") and (el.tag == "forward" or el in notes):
            measure.remove(el)
    insert_at = list(measure).index(children[last + 1]) if last + 1 < len(children) else len(measure)
    cursor, new = 0, []
    for t, (length, ratio), (_, _, group) in zip(times, lengths, events):
        gap = round(t * divisions) - cursor
        if gap > 0:
            forward = ET.Element("forward")
            ET.SubElement(forward, "duration").text = str(gap)
            new.append(forward)
        for note in group:
            note.find("duration").text = str(round(length * divisions))
            for old in note.findall("time-modification"):
                note.remove(old)
            if ratio:
                tm = ET.Element("time-modification")
                ET.SubElement(tm, "actual-notes").text = str(ratio[0])
                ET.SubElement(tm, "normal-notes").text = str(ratio[1])
                after = [i for i, c in enumerate(note) if c.tag in ("type", "dot", "accidental")]
                note.insert(after[-1] + 1 if after else len(note), tm)
            new.append(note)
        cursor = round(t * divisions) + round(length * divisions)
    for offset, el in enumerate(new):
        measure.insert(insert_at + offset, el)
    following = list(measure)[insert_at + len(new):]
    backup = next((el for el in following if el.tag == "backup"), None)
    if backup is not None and following and following[0] is backup:
        backup.find("duration").text = str(cursor)


def write_tuplets(groups):
    """Rewrite tuplet groups [(part, measure, events, actual, normal)]: each note becomes
    normal/actual of its written length with that tuplet ratio (Verovio plays durations from
    the ratio), a bracket marks the group, and the next backup rewinds by the voice's change."""
    if not groups:
        return
    for part in {g[0] for g in groups}:  # enough time resolution for the new lengths as whole numbers
        divisions = [int(el.text) for el in part.iter("divisions")]
        targets = [written_length(n) * g[4] / g[3] for g in groups if g[0] is part for e in g[2] for n in e[2]]
        k = next(k for k in (1, 2, 3, 4, 6, 8, 12, 16, 24)
                 if all(abs(t * dv * k - round(t * dv * k)) < 1e-9 for t in targets for dv in divisions))
        if k > 1:
            for el in part.iter():
                if el.tag in ("divisions", "duration"):
                    el.text = str(int(el.text) * k)
    for part, measure, events, actual, normal in groups:
        divisions = 1  # the time resolution in force at this bar
        for m in part.findall("measure"):
            divisions = int(m.findtext("attributes/divisions") or divisions)
            if m is measure:
                break
        grown = 0
        for e in events:
            for note in e[2]:
                duration = note.find("duration")
                new = round(written_length(note) * normal / actual * divisions)
                if note.find("chord") is None:
                    grown += new - int(duration.text)
                duration.text = str(new)
                for old in note.findall("time-modification"):
                    note.remove(old)
                ratio = ET.Element("time-modification")
                ET.SubElement(ratio, "actual-notes").text = str(actual)
                ET.SubElement(ratio, "normal-notes").text = str(normal)
                after = [i for i, c in enumerate(note) if c.tag in ("type", "dot", "accidental")]
                note.insert(after[-1] + 1 if after else len(note), ratio)
                for old in note.findall("notations/tuplet"):
                    note.find("notations").remove(old)
        first, last = events[0][2][0], events[-1][2][0]
        ET.SubElement(notations_of(first), "tuplet", type="start", bracket="yes")
        ET.SubElement(notations_of(last), "tuplet", type="stop")
        seen = False  # the voice's length changed: the next backup must rewind that much more or less
        for el in measure:
            if el is last:
                seen = True
            elif seen and el.tag == "backup":
                el.find("duration").text = str(int(el.find("duration").text) + grown)
                break


SIMILE_MARKS = 5  # marked triplet groups that make a sheet's unmarked threes triplets too


def unmarked_triplets(root):
    """Triplets printed without their "3" (engravers mark the first groups, then stop: simile).
    In simple time plain eighths are beamed in twos or fours, so a beam group of exactly three
    eighths or sixteenths is a triplet. Applied only to a voice that runs past the bar line, and
    only if making all its three-note groups triplets ends it exactly at the bar line. Needs a
    recognized simple time signature: in 6/8, 9/8, 12/8 (or an unknown meter) threes are normal."""
    groups, before, touched = [], {}, {}
    # A sheet that prints some "3"s writes the rest the same way (simile): then every three-eighth
    # beam group in simple time is a triplet, even in a voice that doesn't run past the bar line.
    marked = sum(1 for n in root.iter("note") if n.findtext("time-modification/actual-notes") == "3"
                 and n.find("notations/tuplet[@type='start']") is not None)
    simile = marked >= SIMILE_MARKS
    for part in root.findall("part"):
        divisions, meter, simple = 1, None, False
        for measure in part.findall("measure"):
            divisions = int(measure.findtext("attributes/divisions") or divisions)
            if measure.find("attributes/time/beats") is not None:
                beats, unit = int(measure.findtext("attributes/time/beats")), int(measure.findtext("attributes/time/beat-type"))
                meter, simple = beats * 4 / unit, not (unit == 8 and beats % 3 == 0)
            if meter is None or not simple:
                continue  # unknown time signature (Audiveris can miss it) or compound time: threes are normal
            staves = {int(n.findtext("staff") or 1) for n in measure.iter("note")}
            for staff in staves:
                for voice, events in voice_events(measure, staff, divisions).items():
                    end = max(o + l for o, l, _ in events)
                    if end <= meter + 1e-6 and not simile:
                        continue
                    found, run = [], []
                    for e in events + [None]:
                        lead = e and e[2][0]
                        beam = lead.findtext("beam[@number='1']") if lead is not None else None
                        plain = lead is not None and lead.find("time-modification") is None and lead.find("rest") is None \
                            and lead.findtext("type") in ("eighth", "16th")
                        if plain and beam in ("begin", "continue", "end"):
                            run = [e] if beam == "begin" else run + [e]
                            if beam == "end":
                                if len(run) == 3 and len({r[2][0].findtext("type") for r in run}) == 1:
                                    found.append(run)
                                run = []
                        else:
                            run = []
                    shrink = sum(sum(e[1] for e in g) / 3 for g in found)
                    if found and (simile or end - shrink <= meter + 1e-6):  # no longer runs past the bar line
                        groups += [(part, measure, g, 3, 2) for g in found]
                        before[(id(measure), staff, voice)] = [o for o, _, _ in events] + [end]
                        touched[id(measure)] = (measure, divisions)
    write_tuplets(groups)
    for part in root.findall("part"):  # write_tuplets may have raised the time resolution
        divisions = 1
        for measure in part.findall("measure"):
            divisions = int(measure.findtext("attributes/divisions") or divisions)
            if id(measure) in touched:
                regrid(measure, divisions, before)
    return len(groups)


def regrid(measure, divisions, before):
    """After triplets were fixed in some voices of a bar, move the start of the bar's other voices
    to match. Audiveris times every voice on one shared grid built from note lengths, so a triplet
    read as plain eighths pushes later-starting voices too late. Voices that start at the bar line
    and were corrected give old grid time -> corrected time; a voice that starts later (after a
    forward) is moved through that map, and the backup after it rewinds the same amount less."""
    staves = {int(n.findtext("staff") or 1) for n in measure.iter("note")}
    points = {0.0: 0.0}
    for staff in staves:
        for voice, events in voice_events(measure, staff, divisions).items():
            old = before.get((id(measure), staff, voice))
            if old and abs(old[0]) < 1e-6 and len(old) == len(events) + 1:
                new = [o for o, _, _ in events] + [events[-1][0] + events[-1][1]]
                for t_old, t_new in zip(old, new):
                    if abs(points.get(round(t_old, 6), t_new) - t_new) > 1e-6:
                        return  # the corrected voices disagree about the grid: leave the bar
                    points[round(t_old, 6)] = t_new
    if len(points) < 2:
        return
    xs = sorted(points)

    def moved(t):
        if t >= xs[-1]:
            return t + points[xs[-1]] - xs[-1]
        i = next(i for i in range(1, len(xs)) if xs[i] >= t)
        a, b = xs[i - 1], xs[i]
        return points[a] + (t - a) * (points[b] - points[a]) / (b - a)

    children = list(measure)
    for i, el in enumerate(children):
        if el.tag != "forward" or i == 0 or children[i - 1].tag != "backup":
            continue  # only a voice's lead-in right after a rewind to the bar line
        start = int(el.findtext("duration")) / divisions  # the backup rewinds to the bar line
        shift = round((moved(start) - start) * divisions)
        if shift and int(el.findtext("duration")) + shift >= 0:
            el.find("duration").text = str(int(el.findtext("duration")) + shift)
            later = next((c for c in children[i + 1:] if c.tag == "backup"), None)
            if later is not None:
                later.find("duration").text = str(int(later.findtext("duration")) + shift)


def fix_chord_beams(root):
    """Audiveris repeats a chord's beam on every note of the chord; Verovio expects it on the
    first note only and otherwise drops the whole beamed group (bars play short, notes go
    missing). Keep beams on the chord's first note."""
    for note in root.iter("note"):
        if note.find("chord") is not None:
            for beam in note.findall("beam"):
                note.remove(beam)


def sheet_facts(xml, midi):
    """Key (from the signature: note statistics can pick a neighbor key), meter and the tempo
    Verovio actually played (sheets rarely carry a readable tempo mark: then 120)."""
    from music21 import converter
    signature, k, meter_text = None, None, "4/4"
    try:
        sc = converter.parse(str(xml))
        signature = sc.recurse().getElementsByClass(key.KeySignature).first()
        k = sc.analyze("key")
        if isinstance(signature, key.Key):  # the file names its mode: trust it over note statistics
            k = signature
        elif signature is not None and k.sharps != signature.sharps:
            k = signature.asKey("major")
        meter_text = (sc.recurse().getElementsByClass(meter.TimeSignature).first() or meter.TimeSignature("4/4")).ratioString
    except Exception:  # metadata is cosmetic; playback already works from the engraved MIDI
        pass
    tempos = [e.tempo for track in mido.MidiFile(str(midi)).tracks for e in track if e.type == "set_tempo"]
    bpm = round(mido.tempo2bpm(tempos[0])) if tempos else 120
    return (f"{k.tonic.name.replace('-', '♭')} {k.mode}" if k else "Key unknown"), meter_text, bpm


def play_result(xml, out, title, step, recognized=True, pedals=()):
    """A sheet's MusicXML engraved and voiced for the Studio (stages 2 and 3), with the sheet's
    pedal spans (sheet_labels.pedal_spans) drawn and played."""
    if pedals:
        score = ET.parse(xml).getroot()
        mark_pedals(score, pedals)
        ET.ElementTree(score).write(xml, encoding="UTF-8", xml_declaration=True)
    played = engrave_and_voice(xml, out, step, 2)
    key_text, meter_text, bpm = sheet_facts(xml, out / "score_two_hands.mid")
    # Bars whose rhythm still doesn't add up: 88% of them really are misread (benchmark), but
    # misread bars whose rhythm adds up go unnoticed. No time signature: nothing can be checked.
    # An uploaded MusicXML file wasn't read by us: nothing to flag.
    suspect, judged = broken_bar_list(xml) if recognized else ([], 1)
    return {"engine": "Sheet", "from": "sheet" if recognized else "musicxml", "suspect": suspect, "checked": judged > 0, "notes": len(played["studio"]["notes"]),
            "bpm": bpm, "meter": meter_text, "key": key_text, "title": title, "score": out.name, "player": played["player"],
            "studio": {**played["studio"], "original": None, "timing": [], "bpm": bpm,
                       "per_bar": int(meter_text.split("/")[0])},
            "downloads": [{"label": label, "url": files_url(f), "name": f.name} for label, f in played["downloads"]]}


@app.post("/api/sheets/play")
def play_sheet(req: SheetRequest):
    """An uploaded sheet in the Practice Studio, no recording needed: recognized notes are
    engraved and voiced exactly like a converted recording."""
    source = SHEETS.get(req.source)
    if source is None:
        return JSONResponse({"error": "Upload a sheet to open it for practice."}, status_code=400)
    path, title = source
    homr = req.engine == "homr"
    if path.suffix != ".musicxml" and not (homr_command() if homr else audiveris_command()):
        return JSONResponse({"error": f"Install {'homr' if homr else 'Audiveris'} to read sheets (see README.md)."}, status_code=503)

    def work(step):
        step(0)
        out = Path(tempfile.mkdtemp(prefix="piano-", dir=WORK))  # piano-: note names/colors can restyle it
        if path.suffix == ".musicxml":  # exact notes from a notation app: nothing to recognize or repair
            step(1, "MusicXML: no recognition needed")
            score = ET.parse(path).getroot()
            tempo_from_words(score)  # tempo numbers already in the file win
            xml = out / "score.musicxml"
            ET.ElementTree(score).write(xml, encoding="UTF-8", xml_declaration=True)
            return play_result(xml, out, title, step, recognized=False)
        pdf_info(path)
        step(1)
        if homr:  # its own reading, cached beside the upload; the Audiveris repairs don't change it (benchmark)
            folder = path.parent / "recognized-homr"
            folder.mkdir(exist_ok=True)
            xml = folder / "score.musicxml"
            if not xml.is_file():
                homr_read(path, folder, lambda detail: step(1, detail))
            score, grid = ET.parse(xml).getroot(), pdf_grid(path)  # no .omr: the PDF's own bars
            set_tempos(score, sheet_tempos(path, grid))
            tempo_from_words(score)
            ET.ElementTree(score).write(out / "score.musicxml", encoding="UTF-8", xml_declaration=True)
            return play_result(out / "score.musicxml", out, title, step, pedals=pedal_spans(pedal_marks(path), grid))
        _, scores = sheet_recognition(path, step)
        xml, grid = prepare_audiveris_score(path, scores, out / "score.musicxml")
        return play_result(xml, out, title, step, pedals=pedal_spans(pedal_marks(path), grid))

    return start_job(work, ["Reading the sheet", "Recognizing the music", "Engraving the score", "Making the audio"],
                     [0.03, 0.75, 0.07, 0.15], "Could not prepare this sheet for practice. Try a clearer PDF.")


class CleanRequest(BaseModel):
    source: str


@app.post("/api/sheets/clean")
def clean_sheet(req: CleanRequest):
    source = SHEETS.get(req.source)
    if source is None:
        return JSONResponse({"error": "Upload a sheet to make a clean PDF."}, status_code=400)
    if not tracer_command():
        return JSONResponse({"error": "Install potrace to make a clean PDF (see README.md)."}, status_code=503)
    path, title = source
    if path.suffix == ".musicxml":
        return JSONResponse({"error": "This works on a PDF page. For MusicXML, use Play in Practice Studio "
                                      "(note names and colors are there)."}, status_code=400)

    def work(step):
        step(0)
        pages = pdf_info(path)["pages"]
        step(1)
        out = Path(tempfile.mkdtemp(prefix="clean-", dir=WORK))
        pdf = out / f"{title}-clean.pdf"
        traced = clean_pdf(path, pdf, lambda detail: step(1, detail))
        step(2)
        previews = pdf_previews(pdf, out)
        player = "".join(f'<div class="follow-page"><img src="{files_url(image)}" '
                         f'alt="Clean sheet, page {i}" loading="lazy"/></div>'
                         for i, image in enumerate(previews, 1))
        kept = pages - traced
        info = f"{traced} scanned page{'s' if traced != 1 else ''} traced to vector"
        info += f" · {kept} vector page{'s' if kept != 1 else ''} kept as is" if kept else ""
        return {"title": title, "pages": pages, "info": info + " · Original layout preserved", "player": player,
                "downloads": [{"label": "Clean PDF", "url": files_url(pdf), "name": pdf.name}]}

    return start_job(work, ["Reading the sheet", "Tracing the pages", "Preparing downloads"], [0.05, 0.8, 0.15],
                     "Making the clean PDF failed. Try a clearer scan.")


class ScoreStyleRequest(BaseModel):
    score: str
    naming: str = "letters"
    show_names: bool = False
    color_notes: bool = False
    font: str = "sans"
    label_color: str = "auto"
    note_colors: dict[str, str] | None = None


@app.post("/api/scores/style")
def style_score(req: ScoreStyleRequest):
    """Re-render a converted score with note names/colors (or plain again); seconds, no re-transcription."""
    folder = WORK / req.score
    xml = folder / "score.musicxml"
    if not re.fullmatch(r"piano-[\w-]+", req.score) or not xml.is_file():
        return JSONResponse({"error": "That score is no longer available. Convert the recording again."}, status_code=400)
    if req.naming not in NAMING:
        return JSONResponse({"error": "Choose letter names or fixed-Do solfège."}, status_code=400)
    style = None
    if req.show_names or req.color_notes:
        try:
            style = validate_style(req.show_names, req.color_notes, req.font, req.label_color, req.note_colors)
        except SheetError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
    # A new file name each time so the browser never shows a cached older style.
    # ponytail: earlier styled PDFs stay in the temp folder until it is cleared.
    pdf = folder / f"score-{uuid.uuid4().hex[:8]}.pdf"
    midi = folder / f"{pdf.stem}.mid"  # render() writes one; the original MIDI download stays untouched
    try:
        pages, notes, _ = render(xml, pdf, midi, req.naming, style)
    except UserError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    finally:
        midi.unlink(missing_ok=True)
    return {"player": player_html(pages, notes),
            "pdf": {"label": "PDF", "url": files_url(pdf), "name": "score-labeled.pdf" if style else "score.pdf"}}


class RecordingRequest(BaseModel):
    score: str
    source: str  # a recording uploaded through /api/source


@app.post("/api/scores/recording")
def score_recording(req: RecordingRequest):
    """Follow a real recording with a score read from a sheet: the Studio's "Original audio"
    then plays it, with the waterfall and score highlighting kept in step (recording_sync)."""
    from recording_sync import bar_pins, recording_notes, timing_map
    folder = WORK / req.score
    xml = folder / "score.musicxml"
    if not re.fullmatch(r"piano-[\w-]+", req.score) or not xml.is_file():
        return JSONResponse({"error": "That score is no longer available. Open the sheet again."}, status_code=400)
    source = SOURCES.get(req.source)
    if source is None:
        return JSONResponse({"error": "Upload the recording to follow it with the score."}, status_code=400)
    audio, _ = source

    def work(step):
        step(0)
        notes = recording_notes(audio, cache=audio.parent / "recording_notes.json")
        if not notes:
            raise UserError("No piano notes were found in this recording.")
        step(0, f"{len(notes)} notes heard")
        step(1)
        with tempfile.TemporaryDirectory() as tmp:
            pages, timed, bars = render(xml, Path(tmp) / "score.pdf", Path(tmp) / "score.mid")
            pins = bar_pins(Path(tmp) / "score.mid", [b / 1000 for b in bars], notes)
        matched = sum(1 for p in pins if p[2])
        if matched < 0.3 * len(bars):  # most bars should find their first chord in the recording
            raise UserError(f"The recording doesn't seem to match this score (only {matched} of {len(bars)} bars "
                            "found). Is it the same piece and arrangement?")
        timing = timing_map(pins, max(e for _, e in timed.values()) / 1000, max(b for _, b, _ in notes))
        step(1, f"{matched} of {len(bars)} bars matched")
        return {"original": files_url(audio), "timing": timing, "matched": matched, "bars": len(bars)}

    return start_job(work, ["Listening to the recording", "Following the score"], [0.85, 0.15],
                     "Could not follow this recording with the score.")


@app.post("/api/convert")
def convert(req: ConvertRequest):
    source = SOURCES.get(req.source)
    if source is None:
        return JSONResponse({"error": "Load a recording to convert it."}, status_code=400)
    if req.engine not in ("ByteDance", "Transkun"):
        return JSONResponse({"error": "Unknown engine."}, status_code=400)
    path, title = source
    return start_job(lambda step: transcribe(path, req.engine, max(0.0, req.start), req.end, title, step),
                     STAGES, STAGE_WEIGHT, "Conversion failed. Try the other engine or a shorter section.")


def start_job(work, stages, weights, failure_message):
    """Both conversion flows share queue, progress, cancellation and status polling."""
    job_id = uuid.uuid4().hex
    job = JOBS[job_id] = {"state": "queued", "progress": 0, "stage": -1, "cancel": False,
                          "stages": [{"name": n, "state": "pending", "seconds": None, "detail": ""} for n in stages]}
    began = {}

    def step(i, detail=None, **data):
        if job["cancel"]:
            raise Cancelled()
        now = time.monotonic()
        for j in range(i):  # everything before stage i is finished
            st = job["stages"][j]
            if st["state"] != "done":
                st.update(state="done", seconds=round(now - began.get(j, now), 1))
        if i < len(stages) and job["stages"][i]["state"] == "pending":
            began[i] = now
            job["stages"][i]["state"] = "active"
        if detail and i < len(stages):
            job["stages"][i]["detail"] = detail
        job.update(state="running", stage=i, progress=round(sum(weights[:i]), 3), **data)

    def run():
        with RUN_LOCK:
            if job["cancel"]:
                job.update(state="cancelled")
                return
            try:
                result = work(step)
                step(len(stages))
                job.update(state="done", progress=1, result=result)
            except Cancelled:
                job.update(state="cancelled")
            except (UserError, SheetError) as e:
                job.update(state="error", error=str(e))
            except Exception:
                traceback.print_exc()
                job.update(state="error", error=failure_message)

    threading.Thread(target=run, daemon=True).start()
    return {"job": job_id, "stages": stages}


@app.get("/api/jobs/{job_id}")
def job_status(job_id: str):
    job = JOBS.get(job_id)
    if job is None:
        return JSONResponse({"error": "Unknown job."}, status_code=404)
    return {k: v for k, v in job.items() if k != "cancel"}


@app.post("/api/jobs/{job_id}/cancel")
def cancel(job_id: str):
    """Stops at the next stage boundary (a stage already running finishes first)."""
    job = JOBS.get(job_id)
    if job is None:
        return JSONResponse({"error": "Unknown job."}, status_code=404)
    job["cancel"] = True
    return {"ok": True}


if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port=7861)
