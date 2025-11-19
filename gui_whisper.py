#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import whisper
import threading
import os
import sys
import psutil
import time
from tkinter import Tk, filedialog, Label, Button, StringVar, messagebox, OptionMenu, Frame, Entry
from docx import Document
from pydub import AudioSegment, silence, effects
from pydub.playback import _play_with_simpleaudio as play_with_simpleaudio
import tempfile
import re
import json
import hashlib
import shutil

# --- Опциональное шумоподавление ---
try:
    import noisereduce as nr
    import numpy as np
    from scipy.io import wavfile
    NOISEREDUCE_AVAILABLE = True
except ImportError:
    NOISEREDUCE_AVAILABLE = False

# --- Константы ---
SEGMENT_LENGTH_SEC = 150
PARAGRAPH_SENTENCES = 1
STOP_FLAG = False
SAVE_INTERVAL = 2

# --- Глобальные переменные для аудио воспроизведения ---
play_obj = None
play_thread = None

# --- Утилиты ---
def atomic_write_json(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)

def file_sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(8192), b""):
            h.update(chunk)
    return h.hexdigest()

# --- Функция ускорения аудио ---
def change_speed(segment, speed=1.0):
    if speed == 1.0:
        return segment
    new_frame_rate = int(segment.frame_rate * speed)
    sped_up = segment._spawn(segment.raw_data, overrides={"frame_rate": new_frame_rate})
    return sped_up.set_frame_rate(segment.frame_rate)

# --- Генерация сегментов с таймкодами ---
def generate_segments_with_timestamps(audio, max_segment_sec=SEGMENT_LENGTH_SEC,
                                      min_silence_len=600, silence_thresh_delta=16,
                                      keep_silence=400):
    max_ms = int(max_segment_sec * 1000)
    audio_dbfs = audio.dBFS
    silence_thresh = audio_dbfs - silence_thresh_delta

    non_silent = silence.detect_nonsilent(
        audio,
        min_silence_len=min_silence_len,
        silence_thresh=silence_thresh
    )

    for ns_start, ns_end in non_silent:
        seg_start = max(0, ns_start - keep_silence)
        seg_end = min(len(audio), ns_end + keep_silence)
        seg = audio[seg_start:seg_end]
        local_start = 0
        while local_start < len(seg):
            local_end = min(local_start + max_ms, len(seg))
            chunk = seg[local_start:local_end]
            search_window = 1300
            search_start = max(0, len(chunk) - search_window)
            rel_silences = silence.detect_silence(
                chunk[search_start:],
                min_silence_len=min_silence_len,
                silence_thresh=chunk.dBFS - silence_thresh_delta
            )
            if rel_silences and local_end < len(seg):
                rel_start, rel_end = rel_silences[0]
                adjusted_end = local_start + search_start + rel_end
                if adjusted_end - local_start > 200:
                    local_end = adjusted_end
                    chunk = seg[local_start:local_end]
            abs_start = seg_start + local_start
            abs_end = seg_start + local_end
            yield (chunk, int(abs_start), int(abs_end))
            local_start = local_end

# --- Простое шумоподавление ---
def denoise_basic(segment):
    segment = effects.low_pass_filter(segment, 8000)
    segment = effects.high_pass_filter(segment, 80)
    return segment

# --- Реальное шумоподавление ---
def denoise_real(segment):
    if not NOISEREDUCE_AVAILABLE:
        messagebox.showwarning(
            "Нет noisereduce",
            "Библиотека noisereduce не установлена.\nИспользуется базовое шумоподавление."
        )
        return denoise_basic(segment)

    with tempfile.NamedTemporaryFile(delete=False, suffix=".wav") as tmp_wav:
        segment.export(tmp_wav.name, format="wav")
        rate, data = wavfile.read(tmp_wav.name)

    if data.ndim > 1:
        data = data[:, 0]

    reduced = nr.reduce_noise(y=data.astype(np.float32), sr=rate)
    reduced_path = tempfile.NamedTemporaryFile(delete=False, suffix=".wav").name
    wavfile.write(reduced_path, rate, reduced.astype(np.int16))
    processed = AudioSegment.from_wav(reduced_path)

    os.remove(tmp_wav.name)
    os.remove(reduced_path)
    return processed

# --- Предобработка сегмента ---
def preprocess_segment(segment, denoise_mode, channel_choice):
    if segment.channels > 1:
        if channel_choice.lower() == "левый":
            segment = segment.split_to_mono()[0]
        elif channel_choice.lower() == "правый":
            segment = segment.split_to_mono()[1]

    if denoise_mode.lower() == "фильтры":
        segment = denoise_basic(segment)
    elif denoise_mode.lower() == "реальный":
        segment = denoise_real(segment)

    if segment.frame_rate != 16000 or segment.channels != 1:
        segment = segment.set_frame_rate(16000).set_channels(1)
    processed_wav = tempfile.NamedTemporaryFile(delete=False, suffix=".wav")
    segment.export(processed_wav.name, format="wav")
    return processed_wav.name

# --- Разбивка текста на абзацы ---
def split_into_paragraphs(text, sentences_per_paragraph=3):
    sentences = re.split(r'(?<=[.!?])\s+', text.strip())
    paragraphs = []
    for i in range(0, len(sentences), sentences_per_paragraph):
        para = " ".join(sentences[i:i + sentences_per_paragraph])
        if para:
            paragraphs.append(para)
    return paragraphs

# --- Низкий приоритет ---
def set_low_priority():
    try:
        p = psutil.Process(os.getpid())
        if sys.platform == "win32":
            p.nice(psutil.IDLE_PRIORITY_CLASS)
        else:
            p.nice(10)
    except Exception:
        pass

# --- Транскрипция ---
def transcribe_audio(audio_path, model_name, progress_label, button,
                     denoise_mode, channel_choice, beam_size, speed_factor,
                     start_time_str, end_time_str, language_choice):
    global STOP_FLAG
    STOP_FLAG = False
    set_low_priority()
    start_time = time.time()

    try:
        progress_label.set(f"Загрузка аудио: {audio_path}...")
        audio = AudioSegment.from_file(audio_path)
        audio = change_speed(audio, speed_factor)
        progress_label.set(f"Аудио ускорено x{speed_factor}")

        def parse_time(t):
            if not t:
                return None
            parts = t.split(":")
            if len(parts) == 1:
                return int(parts[0]) * 1000
            elif len(parts) == 2:
                return (int(parts[0]) * 60 + int(parts[1])) * 1000
            else:
                if len(parts) == 3:
                    return (int(parts[0]) * 3600 + int(parts[1]) * 60 + int(parts[2])) * 1000
                raise ValueError("Неверный формат времени")

        start_ms = parse_time(start_time_str)
        end_ms = parse_time(end_time_str)

        if start_ms is not None or end_ms is not None:
            start_ms = start_ms or 0
            end_ms = end_ms or len(audio)
            audio = audio[start_ms:end_ms]
            progress_label.set(f"Аудио обрезано: {start_time_str or '0:00'} — {end_time_str or 'конец'}")

        audio_duration_sec = len(audio) / 1000.0
        progress_label.set(f"Подсчёт сегментов...")

        progress_json_path = os.path.splitext(audio_path)[0] + "_progress.json"
        progress_docx_path = os.path.splitext(audio_path)[0] + "_progress.docx"
        final_docx_path = os.path.splitext(audio_path)[0] + "_transcript.docx"

        try:
            original_sha = file_sha256(audio_path)
            original_mtime = os.path.getmtime(audio_path)
        except Exception:
            original_sha = None
            original_mtime = None

        existing_progress = None
        if os.path.exists(progress_json_path):
            try:
                with open(progress_json_path, "r", encoding="utf-8") as f:
                    existing_progress = json.load(f)
            except Exception:
                existing_progress = None

        current_meta = {
            "audio_path": os.path.abspath(audio_path),
            "audio_sha256": original_sha,
            "audio_mtime": original_mtime,
            "model_name": model_name,
            "denoise_mode": denoise_mode,
            "channel_choice": channel_choice,
            "beam_size": int(beam_size),
            "speed_factor": float(speed_factor),
            "language_choice": language_choice,
            "segment_length_sec": SEGMENT_LENGTH_SEC,
            "min_silence_len": 600,
            "silence_thresh_delta": 16,
            "keep_silence": 400,
        }

        processed_starts = set()
        if existing_progress:
            mismatch = False
            for key in ("audio_sha256", "model_name", "denoise_mode", "channel_choice", "beam_size", "speed_factor", "language_choice"):
                if existing_progress.get(key) != current_meta.get(key):
                    mismatch = True
                    break
            if mismatch:
                bak = progress_json_path + ".backup." + time.strftime("%Y%m%d-%H%M%S")
                try:
                    shutil.move(progress_json_path, bak)
                    if os.path.exists(progress_docx_path):
                        shutil.move(progress_docx_path, progress_docx_path + ".backup." + time.strftime("%Y%m%d-%H%M%S"))
                    messagebox.showinfo("Несовпадение настроек",
                                        f"Найдены существующие данные прогресса, но настройки изменились.\nСтарый прогресс сохранён: {bak}\nНачинаем новый прогресс.")
                    existing_progress = None
                except Exception:
                    existing_progress = None
            else:
                processed_starts = set(existing_progress.get("segments_processed", []))

        all_segments = list(generate_segments_with_timestamps(
            audio,
            max_segment_sec=SEGMENT_LENGTH_SEC,
            min_silence_len=current_meta["min_silence_len"],
            silence_thresh_delta=current_meta["silence_thresh_delta"],
            keep_silence=current_meta["keep_silence"]
        ))
        total_segments = len(all_segments)
        if total_segments == 0:
            messagebox.showwarning("Пустой файл", "Не удалось выделить сегменты.")
            button.config(state="normal")
            return

        progress_label.set(f"Загрузка модели Whisper ({model_name})...")
        model = whisper.load_model(model_name)

        if os.path.exists(progress_docx_path):
            try:
                doc = Document(progress_docx_path)
            except Exception:
                doc = Document()
                doc.add_heading("Транскрипция речи", level=1)
        else:
            doc = Document()
            doc.add_heading("Транскрипция речи", level=1)

        processed_count = len(processed_starts)
        progress_label.set(f"Всего сегментов: {total_segments}. Уже обработано: {processed_count}")

        progress_data = existing_progress or {}
        progress_data.update(current_meta)
        if "segments_processed" not in progress_data:
            progress_data["segments_processed"] = sorted(list(processed_starts))

        idx = 0
        for chunk, seg_start, seg_end in all_segments:
            idx += 1
            if STOP_FLAG:
                atomic_write_json(progress_json_path, progress_data)
                doc.save(progress_docx_path)
                progress_label.set("Процесс остановлен. Прогресс сохранён.")
                button.config(state="normal")
                return

            tol = 50
            already = False
            for ps in progress_data.get("segments_processed", []):
                if abs(ps - seg_start) <= tol:
                    already = True
                    break
            if already:
                progress_label.set(f"Пропущен {idx}/{total_segments} (уже обработан)")
                continue

            processed_path = preprocess_segment(chunk, denoise_mode, channel_choice)

            lang_param = None if language_choice == "авто" else language_choice

            try:
                result = model.transcribe(processed_path, task="transcribe",
                                          language=lang_param, beam_size=int(beam_size))
            except Exception as e:
                doc.add_paragraph(f"[Ошибка на сегменте {seg_start}-{seg_end} ms]: {str(e)}")
                atomic_write_json(progress_json_path, progress_data)
                doc.save(progress_docx_path)
                os.remove(processed_path)
                progress_label.set(f"Ошибка при обработке сегмента {idx}/{total_segments}, пропускаем.")
                continue

            text = result.get("text", "").strip()
            if text:
                paragraphs = split_into_paragraphs(text, PARAGRAPH_SENTENCES)
                for para in paragraphs:
                    doc.add_paragraph(para)
            else:
                doc.add_paragraph(f"[Пустой текст в сегменте {seg_start}-{seg_end} ms]")

            progress_data.setdefault("segments_processed", [])
            progress_data["segments_processed"].append(int(seg_start))
            progress_data["segments_processed"] = sorted(list(set(progress_data["segments_processed"])))
            atomic_write_json(progress_json_path, progress_data)

            doc.save(progress_docx_path)
            try:
                os.remove(processed_path)
            except Exception:
                pass

            processed_count = len(progress_data["segments_processed"])
            progress_label.set(f"Обработано {processed_count}/{total_segments}")

        elapsed = time.time() - start_time
        doc.add_paragraph(f"\nНастройки:\nМодель: {model_name}\nШумодав: {denoise_mode}\nКанал: {channel_choice}\n"
                          f"Скорость: x{speed_factor}\nЛуч ∅: {beam_size}\nЯзык: {language_choice}\n"
                          f"Длительность: {int(audio_duration_sec // 60)}:{int(audio_duration_sec % 60):02d}\n"
                          f"Время: {int(elapsed // 60)}:{int(elapsed % 60):02d}")
        doc.save(final_docx_path)

        if os.path.exists(progress_docx_path):
            try:
                os.remove(progress_docx_path)
            except Exception:
                pass
        if os.path.exists(progress_json_path):
            try:
                os.remove(progress_json_path)
            except Exception:
                pass

        progress_label.set(f"Готово! Файл: {final_docx_path}")
        messagebox.showinfo("Готово", f"Сохранено: {final_docx_path}")

    except Exception as e:
        try:
            if 'progress_data' in locals() and progress_data:
                atomic_write_json(progress_json_path, progress_data)
            if 'doc' in locals():
                doc.save(progress_docx_path)
        except Exception:
            pass
        messagebox.showerror("Ошибка", str(e))
    finally:
        button.config(state="normal")

# --- Остановка ---
def stop_transcription(progress_label):
    global STOP_FLAG
    STOP_FLAG = True
    progress_label.set("Остановка...")

# --- Выбор аудио ---
def choose_audio():
    files = filedialog.askopenfilenames(
        title="Выберите аудиофайлы",
        filetypes=[("Audio Files", "*.mp3 *.wav *.m4a *.flac *.ogg *.webm")]
    )
    if files:
        chosen_files[:] = files
        progress_label.set(f"Выбрано файлов: {len(files)}")
        start_button.config(state="normal")

# --- Воспроизведение аудио ---
def play_audio():
    global play_obj, play_thread
    if not chosen_files:
        messagebox.showwarning("Нет файла", "Сначала выберите аудио.")
        return

    def _play():
        global play_obj
        try:
            audio = AudioSegment.from_file(chosen_files[0])
            audio = change_speed(audio, float(speed_var.get()))
            play_obj = play_with_simpleaudio(audio)
            play_obj.wait_done()
        except Exception as e:
            messagebox.showerror("Ошибка воспроизведения", str(e))

    if play_thread and play_thread.is_alive():
        messagebox.showinfo("Воспроизведение", "Аудио уже проигрывается.")
        return
    play_thread = threading.Thread(target=_play)
    play_thread.start()

def stop_audio():
    global play_obj
    if play_obj:
        play_obj.stop()
        play_obj = None

# --- Запуск ---
def start_transcription():
    if not chosen_files:
        messagebox.showwarning("Нет файла", "Сначала выберите аудио.")
        return

    start_button.config(state="disabled")

    def run():
        for f in chosen_files:
            if STOP_FLAG:
                break
            transcribe_audio(
                f,
                model_var.get(),
                progress_label,
                start_button,
                denoise_var.get(),
                channel_var.get(),
                beam_var.get(),
                float(speed_var.get()),
                start_time_entry.get(),
                end_time_entry.get(),
                language_var.get()
            )
        start_button.config(state="normal")

    threading.Thread(target=run).start()

# --- GUI ---
root = Tk()
root.title("Транскрибер — Offline (с возможностью возобновления)")
root.geometry("700x300")
root.resizable(False, False)

progress_label = StringVar(value="Выберите аудиофайлы для транскрипции")
Label(root, textvariable=progress_label, wraplength=780, justify="center").pack(pady=8)

options_frame = Frame(root)
options_frame.pack(pady=5)

# Порядок: Модель → Язык → Луч → Скорость → Шумодав → Канал

# Модель
Label(options_frame, text="Модель").grid(row=0, column=0)
available = whisper.available_models()
default_model = "large-v3-turbo" if "large-v3-turbo" in available else (available[0] if available else "")
model_var = StringVar(value=default_model)
OptionMenu(options_frame, model_var, *available).grid(row=1, column=0, padx=5)

# Язык
Label(options_frame, text="Язык").grid(row=0, column=1)
language_var = StringVar(value="ru")
OptionMenu(options_frame, language_var, "ru", "en", "авто").grid(row=1, column=1, padx=5)

# Луч
Label(options_frame, text="Луч ∅").grid(row=0, column=2)
beam_var = StringVar(value="1")
OptionMenu(options_frame, beam_var, "1", "3", "5", "10").grid(row=1, column=2, padx=5)

# Скорость
Label(options_frame, text="Скорость").grid(row=0, column=3)
speed_var = StringVar(value="1.7")
OptionMenu(options_frame, speed_var, "1.0", "1.5", "1.6", "1.7").grid(row=1, column=3, padx=5)

# Шумодав
Label(options_frame, text="Шумодав").grid(row=0, column=4)
denoise_var = StringVar(value="нет")
OptionMenu(options_frame, denoise_var, "нет", "фильтры", "реальный").grid(row=1, column=4, padx=5)

# Канал
Label(options_frame, text="Канал").grid(row=0, column=5)
channel_var = StringVar(value="оба")
OptionMenu(options_frame, channel_var, "левый", "правый", "оба").grid(row=1, column=5, padx=5)

# Кнопки выбора и воспроизведения
audio_btn_frame = Frame(root)
audio_btn_frame.pack(pady=6)
Button(audio_btn_frame, text="Выбрать аудио", command=choose_audio, font=("Arial", 11), width=20).grid(row=0, column=0, padx=5)
Button(audio_btn_frame, text="Воспроизвести", command=play_audio, font=("Arial", 11), width=20).grid(row=0, column=1, padx=5)
Button(audio_btn_frame, text="Остановить", command=stop_audio, font=("Arial", 11), width=20).grid(row=0, column=2, padx=5)

# Поля времени
time_frame = Frame(root)
time_frame.pack(pady=3)
Label(time_frame, text="Начать с (мин:сек)").grid(row=0, column=0, padx=3)
start_time_entry = Entry(time_frame, width=8)
start_time_entry.grid(row=0, column=1, padx=3)
Label(time_frame, text="До (мин:сек, опционально)").grid(row=0, column=2, padx=3)
end_time_entry = Entry(time_frame, width=8)
end_time_entry.grid(row=0, column=3, padx=3)

# Кнопки запуска и остановки
process_btn_frame = Frame(root)
process_btn_frame.pack(pady=8)
start_button = Button(process_btn_frame, text="Запустить процесс", command=start_transcription,
                      font=("Arial", 11), width=30, state="disabled")
start_button.grid(row=0, column=0, padx=8)
Button(process_btn_frame, text="Остановить процесс", command=lambda: stop_transcription(progress_label),
       font=("Arial", 11), width=30).grid(row=0, column=1, padx=8)

Label(root, text=f"Макс. сегмент: {SEGMENT_LENGTH_SEC//60} мин | Абзац: {PARAGRAPH_SENTENCES} предложений",
      font=("Arial", 9), fg="gray").pack(side="bottom", pady=5)

chosen_files = []
root.mainloop()
