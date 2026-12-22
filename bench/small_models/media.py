"""Draws the synthetic pages and scenes, and records the synthetic speech.

Everything is generated from cases/media.json into a results folder, so no
image or recording is stored in the repository. Speech needs a text-to-speech
command on the machine (Pocket TTS here); it is a tool of the benchmark, not a
dependency of the project.
"""

import os
import subprocess

import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageFont

FONT = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"


# A clean page, as in a screenshot.
def draw_page(lines, path):
    image = Image.new("RGB", (1000, 90 + 62 * len(lines)), "white")
    draw = ImageDraw.Draw(image)
    font = ImageFont.truetype(FONT, 28)
    for number, line in enumerate(lines):
        draw.text((50, 45 + 62 * number), line, fill="black", font=font)
    image.save(path)


# Make a clean page look like a poor scan: grey, tilted, blurred and noisy.
def scan_page(clean_path, path):
    image = Image.open(clean_path).convert("L").rotate(1.5, expand=True, fillcolor=255)
    image = image.resize((int(image.width * 0.8), int(image.height * 0.8))).filter(ImageFilter.GaussianBlur(0.8))
    pixels = np.asarray(image, dtype=np.float32) * 0.6 + 80
    noise = np.random.default_rng(7).normal(0, 14, pixels.shape)
    Image.fromarray(np.clip(pixels + noise, 0, 255).astype(np.uint8)).convert("RGB").save(path)


# Draw one of the four scenes of the description task.
def draw_scene(kind, path):
    image = Image.new("RGB", (800, 600), "white")
    draw = ImageDraw.Draw(image)
    font = ImageFont.truetype(FONT, 26)
    if kind == "chart":
        draw.text((250, 25), "Vendite per mese", fill="black", font=font)
        for index, (name, height) in enumerate((("Gennaio", 150), ("Febbraio", 230), ("Marzo", 380))):
            left = 120 + 210 * index
            draw.rectangle((left, 520 - height, left + 130, 520), fill="steelblue")
            draw.text((left, 535), name, fill="black", font=font)
    elif kind == "diagram":
        for index, name in enumerate(("Client", "Server", "Database")):
            left = 40 + 260 * index
            draw.rectangle((left, 240, left + 190, 340), outline="black", width=4)
            draw.text((left + 25, 272), name, fill="black", font=font)
            if index < 2:
                draw.line((left + 190, 290, left + 255, 290), fill="black", width=4)
                draw.polygon(((left + 258, 290), (left + 240, 280), (left + 240, 300)), fill="black")
    elif kind == "drawing":
        draw.rectangle((0, 0, 800, 420), fill="lightskyblue")
        draw.rectangle((0, 420, 800, 600), fill="yellowgreen")
        draw.ellipse((620, 50, 730, 160), fill="gold")
        draw.rectangle((180, 280, 420, 480), fill="peru")
        draw.polygon(((150, 280), (450, 280), (300, 160)), fill="firebrick")
        draw.rectangle((270, 380, 330, 480), fill="saddlebrown")
        draw.rectangle((570, 360, 600, 490), fill="saddlebrown")
        draw.ellipse((510, 220, 660, 380), fill="forestgreen")
    elif kind == "table":
        for row, cells in enumerate((("Prodotto", "Quantità"), ("Mele", "12"), ("Pere", "30"), ("Uva", "7"))):
            for column, cell in enumerate(cells):
                left, top = 120 + 280 * column, 130 + 80 * row
                draw.rectangle((left, top, left + 280, top + 80), outline="black", width=3)
                draw.text((left + 25, top + 22), cell, fill="black", font=font)
    else:
        raise ValueError(f"unknown scene: {kind}")
    image.save(path)


# Record one sentence, then a copy with background noise. The rate is the
# 16 kHz mono that speech models expect.
def record(text, clean_path, noisy_path, command):
    raw = clean_path + ".raw.wav"
    subprocess.run([command, "generate", "--language", "italian", "--text", text, "--output-path", raw],
                   check=True, capture_output=True, env={**os.environ, "HF_HUB_OFFLINE": "1"})
    subprocess.run(["ffmpeg", "-y", "-i", raw, "-ar", "16000", "-ac", "1", clean_path], check=True,
                   capture_output=True)
    noise = "anoisesrc=color=pink:amplitude=0.05:sample_rate=16000:seed=7[n];[0:a][n]amix=inputs=2:duration=first"
    subprocess.run(["ffmpeg", "-y", "-i", clean_path, "-filter_complex", noise, "-ar", "16000", "-ac", "1",
                    noisy_path], check=True, capture_output=True)
    os.remove(raw)


# Create every missing file. Returns nothing; names follow the case ids.
def build(cases, folder, tts_command):
    os.makedirs(folder, exist_ok=True)
    for page in cases["pages"]:
        clean = os.path.join(folder, page["id"] + "-clean.png")
        draw_page(page["lines"], clean)
        scan_page(clean, os.path.join(folder, page["id"] + "-scan.png"))
    for scene in cases["scenes"]:
        draw_scene(scene["kind"], os.path.join(folder, scene["id"] + ".png"))
    if tts_command is None:
        return
    for item in cases["speech"]:
        clean = os.path.join(folder, item["id"] + "-clean.wav")
        noisy = os.path.join(folder, item["id"] + "-noisy.wav")
        if not os.path.exists(noisy):
            record(item["text"], clean, noisy, tts_command)
