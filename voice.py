# -*- coding: utf-8 -*-
"""
Голосовой ввод HDContainer.

Держишь горячую клавишу (по умолчанию левый Alt) — над часами появляется
анимированный индикатор, HDContainer слушает микрофон. Отпустил — речь
распознаётся (Whisper) и отдаётся LLM:

  * ничего не выделено  -> диктовка: текст причёсывается (пунктуация, ошибки
    распознавания, слова-паразиты) и вставляется в поле ввода под курсором,
    а если курсор не в поле — кладётся в буфер обмена;
  * выделен текст       -> сказанное — это инструкция к выделенному
    («переведи», «причеши», «проверь на ошибки»); результат заменяет выделение
    (или уходит в буфер). Если это вопрос о тексте — ответ идёт в буфер.

Модули: voice_sys (Win32: микрофон, буфер, клавиши, UI Automation),
voice_engines (Whisper, Claude Code / Anthropic API / OpenAI-совместимые).
"""

import ctypes
import json
import math
import os
import queue
import threading
import time
import traceback
from ctypes import wintypes

import tkinter as tk

import voice_engines as ve
import voice_recovery as vr
import voice_sys as vs

try:
    from PIL import Image, ImageDraw, ImageFilter, ImageFont
    HAVE_PIL = True
except Exception:
    HAVE_PIL = False

WM_HOTKEY = 0x0312
HOTKEY_ID = 0xB0CE
# клавиши, которые можно назначить горячими БЕЗ модификатора: F1-F24, Pause,
# ScrollLock, PrtSc (объявлено вне класса: внутри него `set` — метод настроек)
PLAIN_HOTKEYS_OK = frozenset(range(0x70, 0x88)) | {0x13, 0x91, 0x2C}


def vocab_cut(text, budget=800):
    """Shorten the STT vocabulary for Groq (Whisper prompt limit 224 tokens): ~800
    Latin chars; a non-ASCII char counts double (Cyrillic costs more tokens). Cuts at
    a word / comma boundary."""
    t = (text or "").strip()
    used = 0
    for i, ch in enumerate(t):
        used += 1 if ord(ch) < 128 else 2
        if used > budget:
            cut = t[:i]
            if "," in t:
                # Glossary entries can contain spaces. Never send half a name.
                return cut.rstrip(" ,") if ch == "," else cut.rpartition(",")[0].rstrip()
            return (cut.rpartition(" ")[0] or cut).rstrip()
    return t


# ---------------------------------------------------------------------------
#  Строки (7 языков, как в основном приложении)
# ---------------------------------------------------------------------------
VSTR = {
    "menu": {"en": "Voice input", "ru": "Голосовой ввод", "es": "Entrada por voz", "pt": "Entrada por voz", "de": "Spracheingabe", "fr": "Saisie vocale", "zh": "语音输入"},
    "title": {"en": "Voice input", "ru": "Голосовой ввод", "es": "Entrada por voz", "pt": "Entrada por voz", "de": "Spracheingabe", "fr": "Saisie vocale", "zh": "语音输入"},
    "intro": {
        "en": "Hold the hotkey and speak. Nothing selected — your speech becomes clean text: it is typed into the field under the cursor, or copied to the clipboard. Text selected — what you say is an instruction for it: “translate to English”, “tidy up”, “check for mistakes”.",
        "ru": "Зажми горячую клавишу и говори. Ничего не выделено — речь превращается в чистый текст: он вставляется в поле под курсором или копируется в буфер. Выделен текст — сказанное становится инструкцией к нему: «переведи на английский», «причеши», «проверь на ошибки».",
        "es": "Mantén la tecla y habla. Sin selección — tu voz se convierte en texto limpio: se escribe en el campo bajo el cursor o se copia al portapapeles. Con texto seleccionado — lo que dices es una instrucción: «traduce al inglés», «pule el texto», «revisa errores».",
        "pt": "Segure o atalho e fale. Sem seleção — sua fala vira texto limpo: é digitado no campo sob o cursor ou copiado para a área de transferência. Com texto selecionado — o que você diz é uma instrução: “traduza para o inglês”, “arrume o texto”, “verifique erros”.",
        "de": "Halte den Hotkey gedrückt und sprich. Nichts markiert — deine Sprache wird zu sauberem Text: er wird ins Feld unter dem Cursor getippt oder in die Zwischenablage kopiert. Text markiert — das Gesagte ist eine Anweisung dafür: „ins Englische übersetzen“, „glätten“, „auf Fehler prüfen“.",
        "fr": "Maintiens le raccourci et parle. Rien de sélectionné — ta voix devient un texte propre : il est saisi dans le champ sous le curseur ou copié dans le presse-papiers. Texte sélectionné — ce que tu dis est une consigne : « traduis en anglais », « mets au propre », « vérifie les fautes ».",
        "zh": "按住快捷键说话。未选中文本——语音变成整洁的文字：输入到光标所在的输入框，或复制到剪贴板。选中了文本——你说的话就是对它的指令：“翻译成英文”“润色”“检查错误”。"},
    "enable": {"en": "Enable voice input", "ru": "Включить голосовой ввод", "es": "Activar entrada por voz", "pt": "Ativar entrada por voz", "de": "Spracheingabe aktivieren", "fr": "Activer la saisie vocale", "zh": "启用语音输入"},
    "sec_hotkey": {"en": "Hotkey", "ru": "Горячая клавиша", "es": "Atajo", "pt": "Atalho", "de": "Hotkey", "fr": "Raccourci", "zh": "快捷键"},
    "change": {"en": "Change…", "ru": "Изменить…", "es": "Cambiar…", "pt": "Alterar…", "de": "Ändern…", "fr": "Modifier…", "zh": "更改…"},
    "hk_plain": {"en": "A plain key can't be the hotkey: it would stop working everywhere. Use a combination (Ctrl/Alt/Shift/Win + key), a single Alt/Ctrl/Shift/Win, or an F-key.", "ru": "Одиночная клавиша не может быть горячей: она перестала бы работать везде. Используйте сочетание (Ctrl/Alt/Shift/Win + клавиша), одиночный Alt/Ctrl/Shift/Win или F-клавишу.", "es": "Una tecla sola no puede ser el atajo: dejaría de funcionar en todas partes. Usa una combinación (Ctrl/Alt/Shift/Win + tecla), un Alt/Ctrl/Shift/Win solo o una tecla F.", "pt": "Uma tecla sozinha não pode ser o atalho: ela deixaria de funcionar em todo lugar. Use uma combinação (Ctrl/Alt/Shift/Win + tecla), um Alt/Ctrl/Shift/Win sozinho ou uma tecla F.", "de": "Eine einzelne Taste kann nicht die Hotkey sein: sie würde überall nicht mehr funktionieren. Nutze eine Kombination (Strg/Alt/Umschalt/Win + Taste), ein einzelnes Alt/Strg/Umschalt/Win oder eine F-Taste.", "fr": "Une touche seule ne peut pas être le raccourci : elle ne fonctionnerait plus nulle part. Utilise une combinaison (Ctrl/Alt/Maj/Win + touche), un Alt/Ctrl/Maj/Win seul ou une touche F.", "zh": "单个按键不能作为热键：它将在所有地方失效。请使用组合键（Ctrl/Alt/Shift/Win + 键）、单独的 Alt/Ctrl/Shift/Win 或 F 键。"},
    "hist_menu": {"en": "Dictation history", "ru": "История диктовок", "es": "Historial de dictados", "pt": "Histórico de ditados", "de": "Diktierverlauf", "fr": "Historique des dictées", "zh": "听写历史"},
    "o_original": {"en": "Original transcript kept", "ru": "Оставлен исходный текст", "es": "Se conservó la transcripción original", "pt": "Transcrição original mantida", "de": "Originaltext beibehalten", "fr": "Transcription originale conservée", "zh": "已保留原始转写"},
    "hist_audio": {"en": "This PC keeps up to 20 full recordings plus the last long one (60 s+). Clearing history deletes them all.", "ru": "На этом ПК хранятся до 20 полных записей и отдельно последняя длинная (от 60 с). Очистка истории удаляет их все.", "es": "Se guardan hasta 20 grabaciones completas y la última larga (60 s o más) en este equipo. Borrar el historial las elimina todas.", "pt": "Este PC guarda até 20 gravações completas e a última longa (60 s ou mais). Limpar o histórico apaga todas.", "de": "Dieser PC speichert bis zu 20 vollständige Aufnahmen und die letzte lange (ab 60 s). Beim Löschen des Verlaufs werden alle entfernt.", "fr": "Ce PC conserve jusqu’à 20 enregistrements complets et le dernier long (60 s ou plus). Effacer l’historique les supprime tous.", "zh": "本机最多保留最近 20 次完整录音，另存最近一次长录音（至少 60 秒）。清除历史记录会删除所有录音。"},
    "hist_empty": {"en": "No dictations yet.", "ru": "Диктовок пока нет.", "es": "Aún no hay dictados.", "pt": "Ainda não há ditados.", "de": "Noch keine Diktate.", "fr": "Aucune dictée pour l'instant.", "zh": "还没有听写记录。"},
    "hist_nomatch": {"en": "Nothing matches.", "ru": "Ничего не найдено.", "es": "Sin coincidencias.", "pt": "Nada encontrado.", "de": "Keine Treffer.", "fr": "Aucun résultat.", "zh": "没有匹配项。"},
    "hist_search": {"en": "Search…", "ru": "Поиск…", "es": "Buscar…", "pt": "Pesquisar…", "de": "Suchen…", "fr": "Rechercher…", "zh": "搜索…"},
    "hist_clear": {"en": "Clear history", "ru": "Очистить историю", "es": "Borrar historial", "pt": "Limpar histórico", "de": "Verlauf löschen", "fr": "Effacer l'historique", "zh": "清空历史"},
    "hist_clear_q": {"en": "Delete all saved dictations?", "ru": "Удалить все сохранённые диктовки?", "es": "¿Eliminar todos los dictados guardados?", "pt": "Excluir todos os ditados salvos?", "de": "Alle gespeicherten Diktate löschen?", "fr": "Supprimer toutes les dictées enregistrées ?", "zh": "删除所有已保存的听写记录？"},
    "hist_busy": {"en": "Some recordings could not be removed. Close open audio files and try again.", "ru": "Не все записи удалось удалить. Закройте открытые аудиофайлы и повторите попытку.", "es": "No se pudieron borrar todas las grabaciones. Cierra los archivos de audio e inténtalo de nuevo.", "pt": "Não foi possível excluir todas as gravações. Feche os arquivos de áudio e tente novamente.", "de": "Einige Aufnahmen konnten nicht gelöscht werden. Schließen Sie offene Audiodateien und versuchen Sie es erneut.", "fr": "Certains enregistrements n’ont pas pu être supprimés. Fermez les fichiers audio et réessayez.", "zh": "部分录音无法删除。请关闭打开的音频文件后重试。"},
    "hist_keep": {"en": "Keep dictation history", "ru": "Сохранять историю диктовок", "es": "Guardar el historial de dictados", "pt": "Manter histórico de ditados", "de": "Diktierverlauf speichern", "fr": "Conserver l'historique des dictées", "zh": "保存听写历史"},
    "hist_note": {"en": "The last %d results are kept on this PC only (%s), so a text that was pasted into the wrong place or lost from the clipboard can be copied again.", "ru": "Последние %d результатов хранятся только на этом ПК (%s): текст, который вставился не туда или пропал из буфера, можно скопировать снова.", "es": "Los últimos %d resultados se guardan solo en este PC (%s): un texto pegado en el lugar equivocado o perdido del portapapeles se puede copiar de nuevo.", "pt": "Os últimos %d resultados ficam apenas neste PC (%s): um texto colado no lugar errado ou perdido da área de transferência pode ser copiado de novo.", "de": "Die letzten %d Ergebnisse bleiben nur auf diesem PC (%s): ein falsch eingefügter oder aus der Zwischenablage verlorener Text lässt sich erneut kopieren.", "fr": "Les %d derniers résultats restent sur ce PC uniquement (%s) : un texte collé au mauvais endroit ou perdu du presse-papiers peut être copié à nouveau.", "zh": "最近 %d 条结果仅保存在本机（%s）：粘贴错位置或从剪贴板丢失的文本可以再次复制。"},
    "hist_open": {"en": "Open history", "ru": "Открыть историю", "es": "Abrir historial", "pt": "Abrir histórico", "de": "Verlauf öffnen", "fr": "Ouvrir l'historique", "zh": "打开历史"},
    "hist_raw": {"en": "Recognized text — processing failed", "ru": "Распознанный текст — обработка не удалась", "es": "Texto reconocido — el procesamiento falló", "pt": "Texto reconhecido — o processamento falhou", "de": "Erkannter Text — Verarbeitung fehlgeschlagen", "fr": "Texte reconnu — traitement échoué", "zh": "已识别文本 — 处理失败"},
    "hist_raw_lbl": {"en": "as recognized:", "ru": "как распознано:", "es": "tal como se reconoció:", "pt": "como reconhecido:", "de": "wie erkannt:", "fr": "tel que reconnu :", "zh": "识别原文："},
    "press_combo": {"en": "Press a key or a combination\n\nEsc — cancel", "ru": "Нажми клавишу или сочетание\n\nEsc — отмена", "es": "Pulsa una tecla o combinación\n\nEsc — cancelar", "pt": "Pressione uma tecla ou combinação\n\nEsc — cancelar", "de": "Taste oder Kombination drücken\n\nEsc — Abbrechen", "fr": "Appuie sur une touche ou une combinaison\n\nÉchap — annuler", "zh": "按下一个键或组合键\n\nEsc — 取消"},
    "llm_remote": {"en": "Claude on another computer — via HDContainer on the PC that has Claude Code", "ru": "Claude на другом компьютере — через HDContainer на ПК, где есть Claude Code", "es": "Claude en otro equipo — a través de HDContainer en el PC que tiene Claude Code", "pt": "Claude em outro computador — via HDContainer no PC que tem o Claude Code", "de": "Claude auf einem anderen Computer — über HDContainer auf dem PC mit Claude Code", "fr": "Claude sur un autre ordinateur — via HDContainer sur le PC qui a Claude Code", "zh": "另一台电脑上的 Claude — 通过装有 Claude Code 的电脑上的 HDContainer"},
    "remote_hint": {"en": "On the PC with Claude Code open Voice input → “Share Claude Code with other computers”, turn it on, and copy the address and key here.", "ru": "На ПК с Claude Code открой «Голосовой ввод» → «Поделиться Claude Code с другими компьютерами», включи и скопируй сюда адрес и ключ.", "es": "En el PC con Claude Code abre Entrada por voz → «Compartir Claude Code con otros equipos», actívalo y copia aquí la dirección y la clave.", "pt": "No PC com o Claude Code abra Entrada por voz → “Compartilhar o Claude Code com outros computadores”, ative e copie aqui o endereço e a chave.", "de": "Öffne auf dem PC mit Claude Code Spracheingabe → „Claude Code mit anderen Computern teilen“, schalte es ein und kopiere Adresse und Schlüssel hierher.", "fr": "Sur le PC qui a Claude Code, ouvre Saisie vocale → « Partager Claude Code avec d’autres ordinateurs », active-le et copie ici l’adresse et la clé.", "zh": "在装有 Claude Code 的电脑上打开“语音输入 → 与其他电脑共享 Claude Code”，开启后把地址和密钥复制到这里。"},
    "remote_url": {"en": "Address (e.g. 100.101.102.103 or http://100.101.102.103:8765/v1)", "ru": "Адрес (например, 100.101.102.103 или http://100.101.102.103:8765/v1)", "es": "Dirección (p. ej. 100.101.102.103 o http://100.101.102.103:8765/v1)", "pt": "Endereço (ex.: 100.101.102.103 ou http://100.101.102.103:8765/v1)", "de": "Adresse (z. B. 100.101.102.103 oder http://100.101.102.103:8765/v1)", "fr": "Adresse (ex. 100.101.102.103 ou http://100.101.102.103:8765/v1)", "zh": "地址（例如 100.101.102.103 或 http://100.101.102.103:8765/v1）"},
    "pan_local": {"en": "Local Whisper settings", "ru": "Настройки локального Whisper", "es": "Ajustes de Whisper local", "pt": "Configurações do Whisper local", "de": "Einstellungen für lokales Whisper", "fr": "Réglages de Whisper local", "zh": "本地 Whisper 设置"},
    "pan_cloud": {"en": "Cloud recognition settings", "ru": "Настройки облачного распознавания", "es": "Ajustes del reconocimiento en la nube", "pt": "Configurações do reconhecimento na nuvem", "de": "Einstellungen der Cloud-Erkennung", "fr": "Réglages de la reconnaissance cloud", "zh": "云端识别设置"},
    "pan_cc": {"en": "Claude Code on this PC", "ru": "Claude Code на этом ПК", "es": "Claude Code en este PC", "pt": "Claude Code neste PC", "de": "Claude Code auf diesem PC", "fr": "Claude Code sur ce PC", "zh": "本机上的 Claude Code"},
    "pan_remote": {"en": "Connection to the other computer", "ru": "Подключение к другому компьютеру", "es": "Conexión con el otro equipo", "pt": "Conexão com o outro computador", "de": "Verbindung zum anderen Computer", "fr": "Connexion à l’autre ordinateur", "zh": "连接到另一台电脑"},
    "pan_oai": {"en": "OpenAI-compatible service", "ru": "OpenAI-совместимый сервис", "es": "Servicio compatible con OpenAI", "pt": "Serviço compatível com OpenAI", "de": "OpenAI-kompatibler Dienst", "fr": "Service compatible OpenAI", "zh": "兼容 OpenAI 的服务"},
    "share_panel": {"en": "Give these to the other computer", "ru": "Это нужно ввести на другом компьютере", "es": "Introduce esto en el otro equipo", "pt": "Informe isto no outro computador", "de": "Dies auf dem anderen Computer eingeben", "fr": "À saisir sur l’autre ordinateur", "zh": "在另一台电脑上填写以下信息"},
    "w_fast": {"en": "Fast mode for short phrases", "ru": "Быстрый режим для коротких фраз", "es": "Modo rápido para frases cortas", "pt": "Modo rápido para frases curtas", "de": "Schnellmodus für kurze Sätze", "fr": "Mode rapide pour les phrases courtes", "zh": "短句快速模式"},
    "w_fast_note": {"en": "Whisper processes only the length of what you said instead of a full 30-second window, and silence at the edges is cut off.", "ru": "Whisper обрабатывает только длину сказанного, а не всё 30-секундное окно; тишина по краям отрезается.", "es": "Whisper procesa solo la duración de lo dicho en lugar de una ventana de 30 s, y se recorta el silencio de los bordes.", "pt": "O Whisper processa só a duração do que foi dito, e não uma janela de 30 s; o silêncio nas bordas é cortado.", "de": "Whisper verarbeitet nur die Länge des Gesagten statt eines 30-Sekunden-Fensters; Stille am Rand wird abgeschnitten.", "fr": "Whisper ne traite que la durée de ce qui est dit au lieu d’une fenêtre de 30 s ; le silence aux bords est coupé.", "zh": "Whisper 只处理实际说话的时长，而不是整个 30 秒窗口；首尾静音会被裁掉。"},
    "w_keep": {"en": "Keep the model loaded", "ru": "Держать модель в памяти", "es": "Mantener el modelo cargado", "pt": "Manter o modelo carregado", "de": "Modell geladen halten", "fr": "Garder le modèle chargé", "zh": "保持模型常驻内存"},
    "w_keep_note": {"en": "No loading delay on the first phrase; uses about 0.5 GB of RAM while HDContainer runs.", "ru": "Первая фраза без задержки на загрузку; занимает ~0,5 ГБ ОЗУ, пока работает HDContainer.", "es": "Sin espera de carga en la primera frase; usa ~0,5 GB de RAM mientras HDContainer funciona.", "pt": "Sem espera de carregamento na primeira frase; usa ~0,5 GB de RAM enquanto o HDContainer roda.", "de": "Keine Ladeverzögerung beim ersten Satz; belegt ~0,5 GB RAM, solange HDContainer läuft.", "fr": "Pas d’attente de chargement à la première phrase ; utilise ~0,5 Go de RAM tant que HDContainer tourne.", "zh": "第一句无需等待加载；HDContainer 运行期间约占 0.5 GB 内存。"},
    "w_threads": {"en": "CPU threads", "ru": "Потоки процессора", "es": "Hilos de CPU", "pt": "Threads da CPU", "de": "CPU-Threads", "fr": "Threads CPU", "zh": "CPU 线程数"},
    "w_thr_auto": {"en": "Auto (%d)", "ru": "Авто (%d)", "es": "Auto (%d)", "pt": "Auto (%d)", "de": "Auto (%d)", "fr": "Auto (%d)", "zh": "自动（%d）"},
    "share_pending": {"en": "Press Save to start sharing.", "ru": "Нажми «Сохранить», чтобы включить.", "es": "Pulsa Guardar para activarlo.", "pt": "Clique em Salvar para ativar.", "de": "Zum Aktivieren auf Speichern klicken.", "fr": "Clique sur Enregistrer pour l’activer.", "zh": "点击“保存”以启用。"},
    "share_none": {"en": "Claude Code isn’t installed on this PC, so there is nothing to share. Turn this off here and choose “Claude on another computer” above.", "ru": "На этом ПК нет Claude Code — делиться нечем. Выключи это здесь и выбери выше «Claude на другом компьютере».", "es": "Este PC no tiene Claude Code, no hay nada que compartir. Desactívalo aquí y elige arriba «Claude en otro equipo».", "pt": "Este PC não tem o Claude Code, não há o que compartilhar. Desative aqui e escolha acima “Claude em outro computador”.", "de": "Auf diesem PC ist kein Claude Code installiert – nichts zu teilen. Schalte es hier aus und wähle oben „Claude auf einem anderen Computer“.", "fr": "Claude Code n’est pas installé sur ce PC : rien à partager. Désactive-le ici et choisis plus haut « Claude sur un autre ordinateur ».", "zh": "本机未安装 Claude Code，无可共享。请在此关闭，并在上方选择“另一台电脑上的 Claude”。"},
    "o_need_model": {"en": "Speech model isn’t downloaded yet", "ru": "Модель распознавания ещё не скачана", "es": "El modelo de voz aún no está descargado", "pt": "O modelo de fala ainda não foi baixado", "de": "Das Sprachmodell ist noch nicht heruntergeladen", "fr": "Le modèle vocal n’est pas encore téléchargé", "zh": "语音模型尚未下载"},
    "o_need_llm": {"en": "Text processing isn’t set up", "ru": "Не настроена обработка текста", "es": "El procesamiento de texto no está configurado", "pt": "O processamento de texto não está configurado", "de": "Textverarbeitung ist nicht eingerichtet", "fr": "Le traitement du texte n’est pas configuré", "zh": "尚未设置文本处理"},
    "sec_share": {"en": "Share Claude Code with other computers", "ru": "Поделиться Claude Code с другими компьютерами", "es": "Compartir Claude Code con otros equipos", "pt": "Compartilhar o Claude Code com outros computadores", "de": "Claude Code mit anderen Computern teilen", "fr": "Partager Claude Code avec d’autres ordinateurs", "zh": "与其他电脑共享 Claude Code"},
    "share_desc": {"en": "This PC processes voice text for your other computers with its Claude Code, so they need neither Claude Code nor an API key. On the other PC choose “Claude on another computer” and paste the address and key shown here. Works over Tailscale or a home network.", "ru": "Этот ПК обрабатывает текст голосового ввода для других ваших компьютеров своим Claude Code — там не нужны ни Claude Code, ни API-ключ. На другом ПК выбери «Claude на другом компьютере» и вставь адрес и ключ отсюда. Работает через Tailscale или домашнюю сеть.", "es": "Este PC procesa el texto de voz de tus otros equipos con su Claude Code; allí no hace falta Claude Code ni clave API. En el otro PC elige «Claude en otro equipo» y pega la dirección y la clave de aquí. Funciona por Tailscale o red doméstica.", "pt": "Este PC processa o texto de voz dos seus outros computadores com o Claude Code dele; lá não é preciso Claude Code nem chave de API. No outro PC escolha “Claude em outro computador” e cole o endereço e a chave daqui. Funciona via Tailscale ou rede doméstica.", "de": "Dieser PC verarbeitet den Sprachtext deiner anderen Computer mit seinem Claude Code – dort brauchst du weder Claude Code noch API-Schlüssel. Wähle auf dem anderen PC „Claude auf einem anderen Computer“ und füge Adresse und Schlüssel von hier ein. Funktioniert über Tailscale oder das Heimnetz.", "fr": "Ce PC traite le texte vocal de tes autres ordinateurs avec son Claude Code : pas besoin de Claude Code ni de clé API là-bas. Sur l’autre PC, choisis « Claude sur un autre ordinateur » et colle l’adresse et la clé d’ici. Fonctionne via Tailscale ou le réseau domestique.", "zh": "这台电脑用自己的 Claude Code 为你的其他电脑处理语音文本，那些电脑无需 Claude Code 或 API 密钥。在另一台电脑上选择“另一台电脑上的 Claude”，并粘贴这里的地址和密钥。可通过 Tailscale 或家庭网络使用。"},
    "share_enable": {"en": "Accept requests from other computers", "ru": "Принимать запросы с других компьютеров", "es": "Aceptar solicitudes de otros equipos", "pt": "Aceitar pedidos de outros computadores", "de": "Anfragen von anderen Computern annehmen", "fr": "Accepter les requêtes d’autres ordinateurs", "zh": "接受其他电脑的请求"},
    "share_on": {"en": "Listening on port %d", "ru": "Слушаю порт %d", "es": "Escuchando en el puerto %d", "pt": "Escutando na porta %d", "de": "Lausche auf Port %d", "fr": "À l’écoute sur le port %d", "zh": "正在监听端口 %d"},
    "share_err": {"en": "Can’t open port %d: %s", "ru": "Не удалось открыть порт %d: %s", "es": "No se pudo abrir el puerto %d: %s", "pt": "Não foi possível abrir a porta %d: %s", "de": "Port %d kann nicht geöffnet werden: %s", "fr": "Impossible d’ouvrir le port %d : %s", "zh": "无法打开端口 %d：%s"},
    "share_port": {"en": "Port", "ru": "Порт", "es": "Puerto", "pt": "Porta", "de": "Port", "fr": "Port", "zh": "端口"},
    "share_addr": {"en": "Address for the other PC", "ru": "Адрес для другого ПК", "es": "Dirección para el otro PC", "pt": "Endereço para o outro PC", "de": "Adresse für den anderen PC", "fr": "Adresse pour l’autre PC", "zh": "供另一台电脑使用的地址"},
    "share_key": {"en": "Key", "ru": "Ключ", "es": "Clave", "pt": "Chave", "de": "Schlüssel", "fr": "Clé", "zh": "密钥"},
    "share_newkey": {"en": "New key", "ru": "Новый ключ", "es": "Nueva clave", "pt": "Nova chave", "de": "Neuer Schlüssel", "fr": "Nouvelle clé", "zh": "新密钥"},
    "copy": {"en": "Copy", "ru": "Копировать", "es": "Copiar", "pt": "Copiar", "de": "Kopieren", "fr": "Copier", "zh": "复制"},
    "copied": {"en": "Copied", "ru": "Скопировано", "es": "Copiado", "pt": "Copiado", "de": "Kopiert", "fr": "Copié", "zh": "已复制"},
    "share_client": {"en": "Paste the address and key shown in Voice input → “Share Claude Code” on the PC that has Claude Code.", "ru": "Вставь адрес и ключ из раздела «Поделиться Claude Code» в голосовом вводе на том ПК, где есть Claude Code.", "es": "Pega la dirección y la clave de Entrada por voz → «Compartir Claude Code» del PC que tiene Claude Code.", "pt": "Cole o endereço e a chave de Entrada por voz → “Compartilhar o Claude Code” do PC que tem o Claude Code.", "de": "Füge Adresse und Schlüssel aus Spracheingabe → „Claude Code teilen“ des PCs mit Claude Code ein.", "fr": "Colle l’adresse et la clé de Saisie vocale → « Partager Claude Code » du PC qui a Claude Code.", "zh": "粘贴装有 Claude Code 的那台电脑上“语音输入 → 共享 Claude Code”中显示的地址和密钥。"},
    "hk_single_note": {"en": "Hold it and talk. Together with another key it works as usual (Alt+Tab, Alt+Shift, Ctrl+C…) and no recording starts.", "ru": "Держишь — идёт запись. Вместе с другой клавишей работает как обычно (Alt+Tab, Alt+Shift, Ctrl+C…), запись не начинается.", "es": "Mantenla pulsada y habla. Junto con otra tecla funciona como siempre (Alt+Tab, Alt+Shift, Ctrl+C…) y no graba.", "pt": "Segure e fale. Junto com outra tecla funciona normalmente (Alt+Tab, Alt+Shift, Ctrl+C…) e não grava.", "de": "Gedrückt halten und sprechen. Zusammen mit einer anderen Taste wirkt sie wie gewohnt (Alt+Tab, Alt+Umschalt, Strg+C…), es wird nicht aufgenommen.", "fr": "Maintiens-la et parle. Avec une autre touche elle fonctionne normalement (Alt+Tab, Alt+Maj, Ctrl+C…), sans enregistrement.", "zh": "按住即录音。与其他键一起按时照常工作（Alt+Tab、Alt+Shift、Ctrl+C…），不会开始录音。"},
    "hk_busy": {"en": "This combination is already used by another program", "ru": "Это сочетание уже занято другой программой", "es": "Otra aplicación ya usa esta combinación", "pt": "Outro programa já usa esta combinação", "de": "Diese Kombination wird bereits von einem anderen Programm verwendet", "fr": "Cette combinaison est déjà utilisée par un autre programme", "zh": "该组合键已被其他程序占用"},
    "mode_hold": {"en": "Hold to talk", "ru": "Удерживать и говорить", "es": "Mantener para hablar", "pt": "Segurar para falar", "de": "Halten zum Sprechen", "fr": "Maintenir pour parler", "zh": "按住说话"},
    "mode_toggle": {"en": "Press to start, press again to finish", "ru": "Нажал — говоришь, нажал ещё раз — готово", "es": "Pulsa para empezar, otra vez para terminar", "pt": "Pressione para começar e de novo para terminar", "de": "Drücken zum Starten, erneut zum Beenden", "fr": "Appuie pour commencer, encore pour terminer", "zh": "按一次开始，再按一次结束"},
    "sec_mic": {"en": "Microphone", "ru": "Микрофон", "es": "Micrófono", "pt": "Microfone", "de": "Mikrofon", "fr": "Microphone", "zh": "麦克风"},
    "mic_default": {"en": "System default", "ru": "Системный по умолчанию", "es": "Predeterminado del sistema", "pt": "Padrão do sistema", "de": "Systemstandard", "fr": "Par défaut du système", "zh": "系统默认"},
    "sec_stt": {"en": "Speech recognition", "ru": "Распознавание речи", "es": "Reconocimiento de voz", "pt": "Reconhecimento de fala", "de": "Spracherkennung", "fr": "Reconnaissance vocale", "zh": "语音识别"},
    "stt_local": {"en": "Local Whisper — offline, free, private", "ru": "Локальный Whisper — офлайн, бесплатно, приватно", "es": "Whisper local — sin conexión, gratis, privado", "pt": "Whisper local — offline, grátis, privado", "de": "Lokales Whisper — offline, kostenlos, privat", "fr": "Whisper local — hors ligne, gratuit, privé", "zh": "本地 Whisper — 离线、免费、私密"},
    "stt_cloud": {"en": "Cloud (OpenAI-compatible: Groq, OpenAI…)", "ru": "Облако (OpenAI-совместимое: Groq, OpenAI…)", "es": "Nube (compatible con OpenAI: Groq, OpenAI…)", "pt": "Nuvem (compatível com OpenAI: Groq, OpenAI…)", "de": "Cloud (OpenAI-kompatibel: Groq, OpenAI…)", "fr": "Cloud (compatible OpenAI : Groq, OpenAI…)", "zh": "云端（兼容 OpenAI：Groq、OpenAI…）"},
    "model": {"en": "Model", "ru": "Модель", "es": "Modelo", "pt": "Modelo", "de": "Modell", "fr": "Modèle", "zh": "模型"},
    "m_base": {"en": "base — fastest, rougher", "ru": "base — самая быстрая, грубее", "es": "base — la más rápida, menos precisa", "pt": "base — mais rápido, menos preciso", "de": "base — am schnellsten, ungenauer", "fr": "base — la plus rapide, moins précise", "zh": "base — 最快，精度较低"},
    "m_small": {"en": "small — balanced (recommended)", "ru": "small — баланс (рекомендуется)", "es": "small — equilibrado (recomendado)", "pt": "small — equilibrado (recomendado)", "de": "small — ausgewogen (empfohlen)", "fr": "small — équilibré (recommandé)", "zh": "small — 均衡（推荐）"},
    "m_turbo": {"en": "large-v3-turbo — most accurate, slow on weak CPUs", "ru": "large-v3-turbo — точнее всех, медленно на слабых CPU", "es": "large-v3-turbo — la más precisa, lenta en CPU débiles", "pt": "large-v3-turbo — mais precisa, lenta em CPUs fracas", "de": "large-v3-turbo — am genauesten, langsam auf schwachen CPUs", "fr": "large-v3-turbo — la plus précise, lente sur petit CPU", "zh": "large-v3-turbo — 最准确，弱 CPU 上较慢"},
    "lang": {"en": "Speech language", "ru": "Язык речи", "es": "Idioma del habla", "pt": "Idioma da fala", "de": "Sprache", "fr": "Langue parlée", "zh": "语音语言"},
    "lang_auto": {"en": "Auto-detect", "ru": "Определять автоматически", "es": "Detectar automáticamente", "pt": "Detectar automaticamente", "de": "Automatisch erkennen", "fr": "Détection automatique", "zh": "自动检测"},
    "installed": {"en": "Downloaded and ready", "ru": "Скачана и готова", "es": "Descargado y listo", "pt": "Baixado e pronto", "de": "Heruntergeladen und bereit", "fr": "Téléchargé et prêt", "zh": "已下载，可以使用"},
    "not_installed": {"en": "Not downloaded yet (%d MB)", "ru": "Ещё не скачана (%d МБ)", "es": "Aún no descargado (%d MB)", "pt": "Ainda não baixado (%d MB)", "de": "Noch nicht heruntergeladen (%d MB)", "fr": "Pas encore téléchargé (%d Mo)", "zh": "尚未下载（%d MB）"},
    "download": {"en": "Download", "ru": "Скачать", "es": "Descargar", "pt": "Baixar", "de": "Herunterladen", "fr": "Télécharger", "zh": "下载"},
    "downloading": {"en": "Downloading… %d%%", "ru": "Скачиваю… %d%%", "es": "Descargando… %d%%", "pt": "Baixando… %d%%", "de": "Wird heruntergeladen… %d%%", "fr": "Téléchargement… %d%%", "zh": "正在下载… %d%%"},
    "delete_model": {"en": "Delete", "ru": "Удалить", "es": "Eliminar", "pt": "Excluir", "de": "Löschen", "fr": "Supprimer", "zh": "删除"},
    "preset": {"en": "Service", "ru": "Сервис", "es": "Servicio", "pt": "Serviço", "de": "Dienst", "fr": "Service", "zh": "服务"},
    "url": {"en": "API URL", "ru": "Адрес API", "es": "URL de la API", "pt": "URL da API", "de": "API-URL", "fr": "URL de l’API", "zh": "API 地址"},
    "key": {"en": "API key", "ru": "API-ключ", "es": "Clave API", "pt": "Chave de API", "de": "API-Schlüssel", "fr": "Clé API", "zh": "API 密钥"},
    "vocab": {"en": "Glossary: term: how it gets misheard", "ru": "Словарь: термин: как его слышит распознавание", "es": "Glosario: término: cómo se oye mal", "pt": "Glossário: termo: como é mal ouvido", "de": "Glossar: Begriff: wie er verhört wird", "fr": "Glossaire : terme : comment il est mal entendu", "zh": "词汇表：术语: 常被误听为"},
    "gm_on": {"en": "Fast mode: Groq, Gemini", "ru": "Быстрый режим: Groq, Gemini", "es": "Modo rápido: Groq, Gemini", "pt": "Modo rápido: Groq, Gemini", "de": "Schnellmodus: Groq, Gemini", "fr": "Mode rapide : Groq, Gemini", "zh": "快速模式：Groq、Gemini"},
    "gq_key": {"en": "Groq API key (empty = from the Claude PC)", "ru": "Ключ Groq API (пусто — с ПК с Claude)", "es": "Clave de Groq (vacío = del PC con Claude)", "pt": "Chave do Groq (vazio = do PC com Claude)", "de": "Groq-Schlüssel (leer = vom Claude-PC)", "fr": "Clé Groq (vide = du PC Claude)", "zh": "Groq 密钥（留空 = 用 Claude 电脑的）"},
    "gm_note": {"en": "Groq recognizes the speech and processes the text in ~1-2 s, Gemini is its backup; the voice and, when editing, the selected text go to these services. If both fail, the recognition and LLM below work.", "ru": "Groq распознаёт речь и обрабатывает текст за 1–2 с, Gemini — его запасной; голос и выделенный при правке текст уходят в эти сервисы. Если оба не ответили, работают распознавание и LLM ниже.", "es": "Groq reconoce la voz y procesa el texto en ~1-2 s; Gemini es su respaldo. La voz y, al editar, el texto seleccionado van a estos servicios. Si ambos fallan, funcionan el reconocimiento y el LLM de abajo.", "pt": "O Groq reconhece a fala e processa o texto em ~1-2 s; o Gemini é o reserva. A voz e, ao editar, o texto selecionado vão para esses serviços. Se ambos falharem, funcionam o reconhecimento e o LLM abaixo.", "de": "Groq erkennt die Sprache und bearbeitet den Text in ~1-2 s, Gemini ist die Reserve. Die Stimme und beim Bearbeiten der markierte Text gehen an diese Dienste. Fallen beide aus, arbeiten Erkennung und LLM unten.", "fr": "Groq reconnaît la voix et traite le texte en ~1-2 s, Gemini sert de secours. La voix et, en édition, le texte sélectionné partent vers ces services. Si les deux échouent, la reconnaissance et le LLM ci-dessous prennent le relais.", "zh": "Groq 约 1–2 秒识别语音并处理文本，Gemini 作为备用；语音以及编辑时选中的文本会发送到这些服务。两者都失败时使用下方的识别和 LLM。"},
    "gm_key": {"en": "Gemini API key (empty = from the Claude PC)", "ru": "Ключ Gemini API (пусто — с ПК с Claude)", "es": "Clave de Gemini (vacío = del PC con Claude)", "pt": "Chave do Gemini (vazio = do PC com Claude)", "de": "Gemini-Schlüssel (leer = vom Claude-PC)", "fr": "Clé Gemini (vide = du PC Claude)", "zh": "Gemini 密钥（留空 = 用 Claude 电脑的）"},
    "gm_model": {"en": "Gemini model", "ru": "Модель Gemini", "es": "Modelo de Gemini", "pt": "Modelo do Gemini", "de": "Gemini-Modell", "fr": "Modèle Gemini", "zh": "Gemini 模型"},
    "sec_llm": {"en": "Text processing (LLM)", "ru": "Обработка текста (LLM)", "es": "Procesamiento de texto (LLM)", "pt": "Processamento de texto (LLM)", "de": "Textverarbeitung (LLM)", "fr": "Traitement du texte (LLM)", "zh": "文本处理（LLM）"},
    "llm_cc": {"en": "Claude Code — your Claude subscription, no API key", "ru": "Claude Code — подписка Claude, без API-ключа", "es": "Claude Code — tu suscripción de Claude, sin clave API", "pt": "Claude Code — sua assinatura Claude, sem chave de API", "de": "Claude Code — dein Claude-Abo, ohne API-Schlüssel", "fr": "Claude Code — ton abonnement Claude, sans clé API", "zh": "Claude Code — 使用 Claude 订阅，无需 API 密钥"},
    "llm_api": {"en": "Anthropic API key", "ru": "Ключ Anthropic API", "es": "Clave de la API de Anthropic", "pt": "Chave da API da Anthropic", "de": "Anthropic-API-Schlüssel", "fr": "Clé API Anthropic", "zh": "Anthropic API 密钥"},
    "llm_oai": {"en": "OpenAI-compatible — OpenAI, OpenRouter, Gemini, Groq, DeepSeek, Ollama, LM Studio…", "ru": "OpenAI-совместимые — OpenAI, OpenRouter, Gemini, Groq, DeepSeek, Ollama, LM Studio…", "es": "Compatible con OpenAI — OpenAI, OpenRouter, Gemini, Groq, DeepSeek, Ollama, LM Studio…", "pt": "Compatível com OpenAI — OpenAI, OpenRouter, Gemini, Groq, DeepSeek, Ollama, LM Studio…", "de": "OpenAI-kompatibel — OpenAI, OpenRouter, Gemini, Groq, DeepSeek, Ollama, LM Studio…", "fr": "Compatible OpenAI — OpenAI, OpenRouter, Gemini, Groq, DeepSeek, Ollama, LM Studio…", "zh": "兼容 OpenAI — OpenAI、OpenRouter、Gemini、Groq、DeepSeek、Ollama、LM Studio…"},
    "cc_path": {"en": "claude.exe (empty — find automatically)", "ru": "claude.exe (пусто — найти автоматически)", "es": "claude.exe (vacío — buscar automáticamente)", "pt": "claude.exe (vazio — localizar automaticamente)", "de": "claude.exe (leer — automatisch suchen)", "fr": "claude.exe (vide — recherche automatique)", "zh": "claude.exe（留空则自动查找）"},
    "cc_found": {"en": "Found: %s", "ru": "Найден: %s", "es": "Encontrado: %s", "pt": "Encontrado: %s", "de": "Gefunden: %s", "fr": "Trouvé : %s", "zh": "已找到：%s"},
    "cc_missing": {"en": "Claude Code not found. Install it (claude.com/claude-code) and run `claude` once to sign in.", "ru": "Claude Code не найден. Установи его (claude.com/claude-code) и один раз запусти `claude`, чтобы войти.", "es": "No se encontró Claude Code. Instálalo (claude.com/claude-code) y ejecuta `claude` una vez para iniciar sesión.", "pt": "Claude Code não encontrado. Instale-o (claude.com/claude-code) e execute `claude` uma vez para entrar.", "de": "Claude Code nicht gefunden. Installiere es (claude.com/claude-code) und starte `claude` einmal zum Anmelden.", "fr": "Claude Code introuvable. Installe-le (claude.com/claude-code) et lance `claude` une fois pour te connecter.", "zh": "未找到 Claude Code。请安装（claude.com/claude-code）并运行一次 `claude` 登录。"},
    "model_empty_default": {"en": "Model (empty — Claude Code default)", "ru": "Модель (пусто — по умолчанию Claude Code)", "es": "Modelo (vacío — el de Claude Code)", "pt": "Modelo (vazio — padrão do Claude Code)", "de": "Modell (leer — Standard von Claude Code)", "fr": "Modèle (vide — celui de Claude Code)", "zh": "模型（留空则用 Claude Code 默认）"},
    "test": {"en": "Test", "ru": "Проверить", "es": "Probar", "pt": "Testar", "de": "Testen", "fr": "Tester", "zh": "测试"},
    "testing": {"en": "Testing…", "ru": "Проверяю…", "es": "Probando…", "pt": "Testando…", "de": "Teste…", "fr": "Test en cours…", "zh": "测试中…"},
    "test_ok": {"en": "✓ Connection works — answered in %.1f s. Example of the clean-up:", "ru": "✓ Связь есть — ответ за %.1f с. Пример обработки:", "es": "✓ La conexión funciona: respuesta en %.1f s. Ejemplo:", "pt": "✓ A conexão funciona — resposta em %.1f s. Exemplo:", "de": "✓ Verbindung steht — Antwort in %.1f s. Beispiel:", "fr": "✓ La connexion fonctionne — réponse en %.1f s. Exemple :", "zh": "✓ 连接正常——%.1f 秒内响应。处理示例："},
    "test_fail": {"en": "Error: %s", "ru": "Ошибка: %s", "es": "Error: %s", "pt": "Erro: %s", "de": "Fehler: %s", "fr": "Erreur : %s", "zh": "错误：%s"},
    "test_phrase": {"en": "so um this is like a quick connection test i guess", "ru": "ну короче это типа проверка связи эээ наверное", "es": "pues eh esto es como una prueba de conexión creo", "pt": "então tipo isso é um teste de conexão eu acho", "de": "also ähm das ist so ein verbindungstest glaube ich", "fr": "alors euh c'est genre un test de connexion je crois", "zh": "嗯那个这个就是一个连接测试吧"},
    "sec_behavior": {"en": "Behavior", "ru": "Поведение", "es": "Comportamiento", "pt": "Comportamento", "de": "Verhalten", "fr": "Comportement", "zh": "行为"},
    "cleanup": {"en": "Clean up dictation with the LLM", "ru": "Причёсывать диктовку через LLM", "es": "Pulir el dictado con el LLM", "pt": "Polir o ditado com o LLM", "de": "Diktat mit dem LLM glätten", "fr": "Mettre au propre la dictée avec le LLM", "zh": "用 LLM 润色听写"},
    "cleanup_note": {"en": "Off — the recognized text is inserted as is (faster). Selected-text commands always use the LLM.", "ru": "Выкл — распознанный текст вставляется как есть (быстрее). Команды к выделенному тексту всегда идут через LLM.", "es": "Desactivado — el texto reconocido se inserta tal cual (más rápido). Las órdenes sobre texto seleccionado siempre usan el LLM.", "pt": "Desligado — o texto reconhecido é inserido como está (mais rápido). Comandos sobre texto selecionado sempre usam o LLM.", "de": "Aus — der erkannte Text wird unverändert eingefügt (schneller). Befehle für markierten Text nutzen immer das LLM.", "fr": "Désactivé — le texte reconnu est inséré tel quel (plus rapide). Les consignes sur un texte sélectionné passent toujours par le LLM.", "zh": "关闭时直接插入识别结果（更快）。针对选中文本的指令始终使用 LLM。"},
    "autopaste": {"en": "Type the result into the text field under the cursor", "ru": "Вставлять результат в поле ввода под курсором", "es": "Escribir el resultado en el campo bajo el cursor", "pt": "Inserir o resultado no campo sob o cursor", "de": "Ergebnis ins Textfeld unter dem Cursor einfügen", "fr": "Insérer le résultat dans le champ sous le curseur", "zh": "将结果输入到光标所在的输入框"},
    "restore": {"en": "Keep my clipboard as it was after inserting", "ru": "После вставки возвращать прежнее содержимое буфера", "es": "Conservar mi portapapeles tras insertar", "pt": "Manter minha área de transferência após inserir", "de": "Zwischenablage nach dem Einfügen wiederherstellen", "fr": "Rétablir mon presse-papiers après insertion", "zh": "插入后恢复原剪贴板内容"},
    "sec_prompts": {"en": "Instructions for the LLM", "ru": "Инструкции для LLM", "es": "Instrucciones para el LLM", "pt": "Instruções para o LLM", "de": "Anweisungen für das LLM", "fr": "Consignes pour le LLM", "zh": "LLM 指令"},
    "p_dict": {"en": "Dictation (nothing selected)", "ru": "Диктовка (ничего не выделено)", "es": "Dictado (sin selección)", "pt": "Ditado (nada selecionado)", "de": "Diktat (nichts markiert)", "fr": "Dictée (rien de sélectionné)", "zh": "听写（未选中文本）"},
    "p_edit": {"en": "Working with selected text", "ru": "Работа с выделенным текстом", "es": "Trabajo con texto seleccionado", "pt": "Trabalho com texto selecionado", "de": "Arbeit mit markiertem Text", "fr": "Travail sur le texte sélectionné", "zh": "处理选中的文本"},
    "reset": {"en": "Reset to default", "ru": "Сбросить", "es": "Restablecer", "pt": "Redefinir", "de": "Zurücksetzen", "fr": "Réinitialiser", "zh": "恢复默认"},
    "close": {"en": "Close", "ru": "Закрыть", "es": "Cerrar", "pt": "Fechar", "de": "Schließen", "fr": "Fermer", "zh": "关闭"},
    # оверлей
    "o_listen": {"en": "Listening", "ru": "Слушаю", "es": "Escuchando", "pt": "Ouvindo", "de": "Höre zu", "fr": "J’écoute", "zh": "正在聆听"},
    "o_listen_sub": {"en": "%s · Esc — cancel", "ru": "%s · Esc — отмена", "es": "%s · Esc — cancelar", "pt": "%s · Esc — cancelar", "de": "%s · Esc — Abbrechen", "fr": "%s · Échap — annuler", "zh": "%s · Esc — 取消"},
    "o_warm": {"en": "Loading speech model…", "ru": "Загружаю модель речи…", "es": "Cargando el modelo de voz…", "pt": "Carregando o modelo de fala…", "de": "Sprachmodell wird geladen…", "fr": "Chargement du modèle vocal…", "zh": "正在加载语音模型…"},
    "o_recog": {"en": "Recognizing", "ru": "Распознаю", "es": "Reconociendo", "pt": "Reconhecendo", "de": "Erkenne", "fr": "Reconnaissance", "zh": "正在识别"},
    "o_recheck": {"en": "Checking audio locally", "ru": "Проверяю запись на ПК", "es": "Verificando audio local", "pt": "Verificando áudio local", "de": "Prüfe Aufnahme lokal", "fr": "Vérification audio locale", "zh": "正在本机复核录音"},
    "o_repaired": {"en": "Passage restored locally", "ru": "Фрагмент восстановлен", "es": "Fragmento recuperado", "pt": "Trecho recuperado", "de": "Abschnitt ergänzt", "fr": "Passage récupéré", "zh": "已在本机恢复片段"},
    "o_gap": {"en": "Possible missing speech", "ru": "Возможен пропуск речи", "es": "Posible omisión", "pt": "Possível omissão", "de": "Mögliche Lücke", "fr": "Passage peut-être omis", "zh": "可能有语音遗漏"},
    "o_think": {"en": "Thinking", "ru": "Обрабатываю", "es": "Procesando", "pt": "Processando", "de": "Verarbeite", "fr": "Traitement", "zh": "正在处理"},
    "o_pasted": {"en": "Inserted", "ru": "Вставлено", "es": "Insertado", "pt": "Inserido", "de": "Eingefügt", "fr": "Inséré", "zh": "已插入"},
    "o_copied": {"en": "Copied to clipboard", "ru": "Скопировано в буфер", "es": "Copiado al portapapeles", "pt": "Copiado para a área de transferência", "de": "In die Zwischenablage kopiert", "fr": "Copié dans le presse-papiers", "zh": "已复制到剪贴板"},
    "o_copied_paste": {"en": "Copied — paste with Ctrl+V", "ru": "Скопировано — вставь Ctrl+V", "es": "Copiado — pega con Ctrl+V", "pt": "Copiado — cole com Ctrl+V", "de": "Kopiert — mit Strg+V einfügen", "fr": "Copié — colle avec Ctrl+V", "zh": "已复制——按 Ctrl+V 粘贴"},
    "o_rec_end": {"en": "Recording stops in %d s", "ru": "Запись остановится через %d с", "es": "La grabación se detiene en %d s", "pt": "A gravação para em %d s", "de": "Aufnahme endet in %d s", "fr": "L’enregistrement s’arrête dans %d s", "zh": "录音将在 %d 秒后停止"},
    "o_answer": {"en": "Answer copied to clipboard", "ru": "Ответ скопирован в буфер", "es": "Respuesta copiada al portapapeles", "pt": "Resposta copiada", "de": "Antwort kopiert", "fr": "Réponse copiée", "zh": "回答已复制到剪贴板"},
    "o_nothing": {"en": "Didn’t catch that", "ru": "Ничего не расслышал", "es": "No te he oído", "pt": "Não entendi", "de": "Nichts verstanden", "fr": "Je n’ai rien entendu", "zh": "没有听清"},
    "o_cancel": {"en": "Cancelled", "ru": "Отменено", "es": "Cancelado", "pt": "Cancelado", "de": "Abgebrochen", "fr": "Annulé", "zh": "已取消"},
    "o_err": {"en": "Something went wrong", "ru": "Что-то пошло не так", "es": "Algo salió mal", "pt": "Algo deu errado", "de": "Etwas ist schiefgelaufen", "fr": "Un problème est survenu", "zh": "出错了"},
    "o_err_mic": {"en": "Microphone unavailable", "ru": "Микрофон недоступен", "es": "Micrófono no disponible", "pt": "Microfone indisponível", "de": "Mikrofon nicht verfügbar", "fr": "Microphone indisponible", "zh": "麦克风不可用"},
    "o_err_mic_sub": {"en": "Check Windows › Privacy › Microphone", "ru": "Проверь Параметры › Конфиденциальность › Микрофон", "es": "Revisa Windows › Privacidad › Micrófono", "pt": "Verifique Windows › Privacidade › Microfone", "de": "Prüfe Windows › Datenschutz › Mikrofon", "fr": "Vérifie Windows › Confidentialité › Micro", "zh": "请检查 Windows › 隐私 › 麦克风"},
    "o_setup": {"en": "Voice input needs setting up", "ru": "Голосовой ввод нужно настроить", "es": "Hay que configurar la entrada por voz", "pt": "Configure a entrada por voz", "de": "Spracheingabe muss eingerichtet werden", "fr": "La saisie vocale doit être configurée", "zh": "需要先设置语音输入"},
    "o_click": {"en": "Click here to open settings", "ru": "Нажми, чтобы открыть настройки", "es": "Haz clic para abrir los ajustes", "pt": "Clique para abrir as configurações", "de": "Klicke, um die Einstellungen zu öffnen", "fr": "Clique pour ouvrir les paramètres", "zh": "点击打开设置"},
    "o_raw": {"en": "LLM failed — inserted raw text", "ru": "LLM не ответил — вставлен текст как есть", "es": "El LLM falló — texto sin procesar", "pt": "O LLM falhou — texto bruto inserido", "de": "LLM-Fehler — Rohtext eingefügt", "fr": "Échec du LLM — texte brut inséré", "zh": "LLM 失败——已插入原始文本"},
}

LANG_GET = lambda: "en"


def V(key, *args):
    s = VSTR.get(key, {})
    txt = s.get(LANG_GET()) or s.get("en") or key
    return (txt % args) if args else txt

ARM_MS_MAX = 5000           # longest allowed hold before a single-modifier dictation key starts recording

DEFAULTS = {
    "enabled": True,
    "hk_mods": 0, "hk_vk": vs.VK_LMENU, "mode": "hold",
    "arm_ms": 1000,         # that hold time in ms (Settings -> Hotkeys)
    "mic": "",
    "stt": "local", "w_model": "small", "lang": "ru", "stt_prompt": "",
    "stt_preset": "groq", "stt_url": "https://api.groq.com/openai/v1", "stt_key": "",
    "stt_model": "whisper-large-v3-turbo",
    "llm": "claude_code", "cc_path": "", "cc_model": "",
    "an_key": "", "an_model": "claude-opus-5",
    "oa_preset": "openai", "oa_url": "https://api.openai.com/v1", "oa_key": "",
    "oa_model": "gpt-4.1-mini",
    "cleanup": True, "autopaste": True, "restore_clip": True,
    "w_fast": True, "w_keep": False, "w_threads": 0, "m117_keep_off": False, "m1222_lang_ru": False,
    "p_dict": "", "p_edit": "",
    "share_enabled": False, "share_port": 8765, "share_token": "",
    "rm_url": "", "rm_key": "",
    "gm_on": True, "gm_key": "", "gm_model": "", "gm_key_rm": "", "gq_key": "", "gq_key_rm": "",
    "history": True,
}
HISTORY_MAX = 200
AUDIO_FILES = ("voice_last.wav", "voice_last_long.wav")
AUDIO_ARCHIVE = tuple("voice_history_%02d.wav" % i for i in range(1, 20))
SECRET_KEYS = {"stt_key", "an_key", "oa_key", "share_token", "rm_key", "gm_key", "gm_key_rm", "gq_key", "gq_key_rm"}

# ---------------------------------------------------------------------------
#  Палитра состояний индикатора
# ---------------------------------------------------------------------------
STATE_COLORS = {
    "listen": ((0, 224, 255), (255, 56, 196)),
    "warm": ((0, 224, 255), (120, 130, 255)),
    "recog": ((96, 140, 255), (0, 224, 255)),
    "think": ((178, 92, 255), (0, 224, 255)),
    "pasted": ((46, 224, 150), (0, 224, 255)),
    "copied": ((46, 224, 150), (0, 224, 255)),
    "answer": ((46, 224, 150), (178, 92, 255)),
    "nothing": ((150, 156, 168), (90, 96, 110)),
    "cancel": ((150, 156, 168), (90, 96, 110)),
    "error": ((255, 84, 72), (255, 160, 60)),
    "setup": ((255, 176, 48), (255, 84, 72)),
    "done": ((64, 232, 160), (255, 204, 92)),     # a torrent download finished
    "started": ((0, 224, 255), (120, 150, 255)),  # a .torrent was opened
    "on": ((46, 224, 150), (0, 224, 255)),        # a key script was switched on
    "off": ((150, 156, 168), (90, 96, 110)),      # ... or off
}
# "copied" / "answer" got a caption 2026-11-30: a long dictation landed in the clipboard
# unnoticed and the user thought it was lost (he asked for the notice)
LABEL_STATES = {"error", "setup", "done", "started", "on", "off", "copied", "answer"}
# longest dictation; the last REC_WARN_S seconds show a countdown caption
# (was 300 s with no warning: a 5-minute dictation was cut silently, user 2026-11-30)
REC_MAX_S = 1800
REC_WARN_S = 30
STT_PART_S = 600.0      # longest piece sent to cloud STT in one request
# instant notices: shown at once (no fade-in), replace whatever notice is on screen,
# never queue behind it (user 2026-11-25: the script on/off notice must react at once)
INSTANT_STATES = {"on", "off"}
# programs whose text fields get the text typed in instead of pasted (voice -> game chat)
TYPE_INTO_EXES = {"ts4_x64.exe", "ts4_dx9_x64.exe", "ts4.exe"}
HIDE_AFTER = {"pasted": 2.2, "copied": 8.0, "answer": 8.0, "nothing": 1.6, "cancel": 1.0,
              "error": 7.0, "setup": 8.0, "done": 6.0, "started": 4.0, "on": 1.4, "off": 1.4}

# ---------------------------------------------------------------------------
#  Win32 для оверлея
# ---------------------------------------------------------------------------
u32 = ctypes.WinDLL("user32", use_last_error=True)
g32 = ctypes.WinDLL("gdi32")
k32 = ctypes.WinDLL("kernel32")
WPARAM = ctypes.c_size_t
LPARAM = ctypes.c_ssize_t
LRESULT = ctypes.c_ssize_t
WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT, WPARAM, LPARAM)


class WNDCLASSEXW(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.UINT), ("style", wintypes.UINT), ("lpfnWndProc", WNDPROC),
                ("cbClsExtra", ctypes.c_int), ("cbWndExtra", ctypes.c_int),
                ("hInstance", wintypes.HINSTANCE), ("hIcon", wintypes.HICON),
                ("hCursor", wintypes.HANDLE), ("hbrBackground", wintypes.HBRUSH),
                ("lpszMenuName", wintypes.LPCWSTR), ("lpszClassName", wintypes.LPCWSTR),
                ("hIconSm", wintypes.HICON)]


class BLENDFUNCTION(ctypes.Structure):
    _fields_ = [("BlendOp", ctypes.c_ubyte), ("BlendFlags", ctypes.c_ubyte),
                ("SourceConstantAlpha", ctypes.c_ubyte), ("AlphaFormat", ctypes.c_ubyte)]


class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [("biSize", wintypes.DWORD), ("biWidth", ctypes.c_long), ("biHeight", ctypes.c_long),
                ("biPlanes", wintypes.WORD), ("biBitCount", wintypes.WORD),
                ("biCompression", wintypes.DWORD), ("biSizeImage", wintypes.DWORD),
                ("biXPelsPerMeter", ctypes.c_long), ("biYPelsPerMeter", ctypes.c_long),
                ("biClrUsed", wintypes.DWORD), ("biClrImportant", wintypes.DWORD)]


class SIZE(ctypes.Structure):
    _fields_ = [("cx", ctypes.c_long), ("cy", ctypes.c_long)]


def _d(fn, res, args):
    fn.restype, fn.argtypes = res, args


_d(u32.RegisterClassExW, wintypes.ATOM, [ctypes.POINTER(WNDCLASSEXW)])
_d(u32.CreateWindowExW, wintypes.HWND,
   [wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD, ctypes.c_int, ctypes.c_int,
    ctypes.c_int, ctypes.c_int, wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, ctypes.c_void_p])
_d(u32.DefWindowProcW, LRESULT, [wintypes.HWND, wintypes.UINT, WPARAM, LPARAM])
_d(u32.DestroyWindow, wintypes.BOOL, [wintypes.HWND])
_d(u32.ShowWindow, wintypes.BOOL, [wintypes.HWND, ctypes.c_int])
_d(u32.SetWindowPos, wintypes.BOOL, [wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int,
                                     ctypes.c_int, ctypes.c_int, wintypes.UINT])
_d(u32.GetWindowLongW, ctypes.c_long, [wintypes.HWND, ctypes.c_int])
_d(u32.SetWindowLongW, ctypes.c_long, [wintypes.HWND, ctypes.c_int, ctypes.c_long])
_d(u32.GetDC, wintypes.HDC, [wintypes.HWND])
_d(u32.ReleaseDC, ctypes.c_int, [wintypes.HWND, wintypes.HDC])
_d(u32.UpdateLayeredWindow, wintypes.BOOL,
   [wintypes.HWND, wintypes.HDC, ctypes.POINTER(wintypes.POINT), ctypes.POINTER(SIZE), wintypes.HDC,
    ctypes.POINTER(wintypes.POINT), wintypes.DWORD, ctypes.POINTER(BLENDFUNCTION), wintypes.DWORD])
_d(u32.SystemParametersInfoW, wintypes.BOOL, [wintypes.UINT, wintypes.UINT, ctypes.c_void_p, wintypes.UINT])
_d(u32.LoadCursorW, wintypes.HANDLE, [wintypes.HINSTANCE, ctypes.c_void_p])
_d(k32.GetModuleHandleW, wintypes.HINSTANCE, [wintypes.LPCWSTR])
_d(g32.CreateCompatibleDC, wintypes.HDC, [wintypes.HDC])
_d(g32.DeleteDC, wintypes.BOOL, [wintypes.HDC])
_d(g32.CreateDIBSection, wintypes.HBITMAP, [wintypes.HDC, ctypes.c_void_p, wintypes.UINT,
                                            ctypes.POINTER(ctypes.c_void_p), wintypes.HANDLE, wintypes.DWORD])
_d(g32.SelectObject, wintypes.HGDIOBJ, [wintypes.HDC, wintypes.HGDIOBJ])
_d(g32.DeleteObject, wintypes.BOOL, [wintypes.HGDIOBJ])

WS_POPUP = 0x80000000
WS_EX_LAYERED = 0x00080000
WS_EX_TOPMOST = 0x00000008
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_NOACTIVATE = 0x08000000
WS_EX_TRANSPARENT = 0x00000020
GWL_EXSTYLE = -20
HWND_TOPMOST = -1
SWP_NOACTIVATE = 0x0010
SWP_SHOWWINDOW = 0x0040
SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SW_HIDE = 0
SW_SHOWNOACTIVATE = 4
WM_LBUTTONUP = 0x0202
WM_MOUSEACTIVATE = 0x0021
WM_SETCURSOR = 0x0020
MA_NOACTIVATE = 3
ULW_ALPHA = 2
SPI_GETWORKAREA = 0x0030


def _dpi_scale():
    try:
        return max(1.0, ctypes.windll.user32.GetDpiForSystem() / 96.0)
    except Exception:
        return 1.0


def _font(names, size):
    if not HAVE_PIL:
        return None
    fdir = os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "Fonts")
    for n in names:
        try:
            return ImageFont.truetype(os.path.join(fdir, n), size)
        except Exception:
            continue
    return ImageFont.load_default()


# ---------------------------------------------------------------------------
#  Индикатор над часами: слоёная окно с per-pixel alpha, рисуем через Pillow
# ---------------------------------------------------------------------------
class Overlay:
    W0, H0 = 460, 136         # логический размер окна (до DPI); запас под свечение и подсказку
    ORB = 30                  # радиус «сферы»

    def __init__(self, root, on_click, log):
        self.root, self.on_click, self.log = root, on_click, log
        self.hwnd = None
        self.state = None
        self.title = ""
        self.sub = ""
        self.rec = None
        self.t_state = 0.0
        self.alpha = 0.0
        self.target_alpha = 0.0
        self.hide_at = 0.0
        self.clickable = False
        self._ticking = False
        self._bars = [0.0] * 5
        self._glow = 0.0
        self._dc = None                 # DC + DIB переиспользуем между кадрами
        self.s = _dpi_scale()
        self.W, self.H = int(self.W0 * self.s), int(self.H0 * self.s)
        self.f_title = _font(["seguisb.ttf", "segoeuib.ttf", "arialbd.ttf"], int(13 * self.s))
        self.f_sub = _font(["segoeui.ttf", "arial.ttf"], int(11 * self.s))
        self._proc = WNDPROC(self._wndproc)

    # ---- окно ----
    def _create(self):
        hinst = k32.GetModuleHandleW(None)
        wc = WNDCLASSEXW()
        wc.cbSize = ctypes.sizeof(WNDCLASSEXW)
        wc.lpfnWndProc = self._proc
        wc.hInstance = hinst
        wc.hCursor = u32.LoadCursorW(None, ctypes.c_void_p(32649))   # IDC_HAND
        wc.lpszClassName = "HDContainerVoiceOverlay"
        u32.RegisterClassExW(ctypes.byref(wc))
        ex = WS_EX_LAYERED | WS_EX_TOPMOST | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE | WS_EX_TRANSPARENT
        self.hwnd = u32.CreateWindowExW(ex, "HDContainerVoiceOverlay", "HDContainer voice",
                                        WS_POPUP, 0, 0, self.W, self.H, None, None, hinst, None)

    def _wndproc(self, hwnd, msg, wp, lp):
        if msg == WM_MOUSEACTIVATE:
            return MA_NOACTIVATE
        if msg == WM_LBUTTONUP and self.clickable:
            self._clicked = True              # tk из нативного колбэка трогать нельзя
            return 0
        return u32.DefWindowProcW(hwnd, msg, wp, lp)

    def _pos(self):
        rc = wintypes.RECT()
        u32.SystemParametersInfoW(SPI_GETWORKAREA, 0, ctypes.byref(rc), 0)
        # целиком внутри рабочей области: окно поверх панели задач та перерисовывает — мерцание
        return rc.right - self.W, rc.bottom - self.H

    def _set_click(self, on):
        self.clickable = on
        ex = u32.GetWindowLongW(self.hwnd, GWL_EXSTYLE) & 0xFFFFFFFF
        ex = (ex & ~WS_EX_TRANSPARENT) if on else (ex | WS_EX_TRANSPARENT)
        u32.SetWindowLongW(self.hwnd, GWL_EXSTYLE, ctypes.c_long(ex - (1 << 32) if ex >= 1 << 31 else ex).value)

    # ---- API ----
    def show(self, state, title, sub="", rec=None, clickable=False, on_click=None):
        self._click_fn = on_click          # this message's own click action, else on_click of the overlay
        if not HAVE_PIL:
            return self._show_fallback(state, title, sub, clickable)
        try:
            if not self.hwnd:
                self._create()
            self.state, self.title, self.sub = state, title, sub
            self.label = False
            if rec is not None:
                self.rec = rec
            self.t_state = time.time()
            self.target_alpha = 1.0
            if state in INSTANT_STATES:
                self.alpha = 1.0               # no fade-in: the press must show at once
            self.hide_at = time.time() + HIDE_AFTER[state] if state in HIDE_AFTER else 0
            self._set_click(clickable)
            x, y = self._pos()
            u32.SetWindowPos(self.hwnd, HWND_TOPMOST, x, y, self.W, self.H,
                             SWP_NOACTIVATE | SWP_SHOWWINDOW)
            if not self._ticking:
                self._ticking = True
                self._tick()
            elif state in INSTANT_STATES:
                self._blit(self._render(time.time()))   # draw now, not at the next tick
        except Exception as ex:
            self.log("overlay show failed: %r" % ex)

    def update(self, sub=None, title=None, label=None):
        if sub is not None:
            self.sub = sub
        if title is not None:
            self.title = title
        if label is not None:
            self.label = label           # caption in a state that normally has none

    def hide(self, delay=0.0):
        self.hide_at = time.time() + delay

    def destroy(self):
        self._free_dc()
        if self.hwnd:
            u32.DestroyWindow(self.hwnd)
            self.hwnd = None
        fb = getattr(self, "_fb", None)
        if fb:
            try:
                fb.destroy()
            except Exception:
                pass

    # ---- анимация ----
    def _tick(self):
        if not self.hwnd:
            self._ticking = False
            return
        if getattr(self, "_clicked", False):
            self._clicked = False
            self.hide(0)
            try:
                (getattr(self, "_click_fn", None) or self.on_click)()
            except Exception as ex:          # the tick below must still reschedule
                self.log("overlay click action failed: %r" % ex)
        now = time.time()
        if self.hide_at and now >= self.hide_at:
            self.target_alpha = 0.0
        # плавное появление/исчезновение. ВАЖНО: при alpha == target не трогаем —
        # иначе 1.0 -> 0.875 -> 1.0 … каждый кадр, и индикатор мерцает
        if self.alpha < self.target_alpha:
            self.alpha = min(self.target_alpha, self.alpha + 1 / 5.0)
        elif self.alpha > self.target_alpha:
            self.alpha = max(self.target_alpha, self.alpha - 1 / 8.0)
        if self.alpha <= 0.0 and self.target_alpha == 0.0:
            u32.ShowWindow(self.hwnd, SW_HIDE)
            self.rec = None
            self._ticking = False
            return
        try:
            self._blit(self._render(now))
        except Exception as ex:
            self.log("overlay render failed: %r" % ex)
        self.root.after(33, self._tick)

    def _render(self, now):
        s, W, H = self.s, self.W, self.H
        t = now
        c1, c2 = STATE_COLORS.get(self.state, STATE_COLORS["listen"])
        img = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        R = int(self.ORB * s)
        cx, cy = W - int(66 * s), H // 2
        raw = self.rec.level if (self.state == "listen" and self.rec is not None) else 0.0
        # свечение реагирует на голос плавно (шум микрофона не должен его дёргать)
        k = 0.25 if raw > self._glow else 0.08
        self._glow += (raw - self._glow) * k
        lvl = self._glow
        # --- свечение ---
        pulse = 0.5 + 0.5 * math.sin(t * 2.4)
        gr = int(R + (7 + 9 * lvl + 2 * pulse) * s)
        box = 2 * (R + int(34 * s))       # с запасом: размытие не должно упираться в край
        glow = Image.new("RGBA", (box, box), (0, 0, 0, 0))
        gd = ImageDraw.Draw(glow)
        ga = int(95 + 70 * lvl + 20 * pulse)
        m = box // 2
        gd.ellipse((m - gr, m - gr, m + gr, m + gr), fill=c1 + (ga,))
        glow = glow.filter(ImageFilter.GaussianBlur(int(9 * s)))
        img.alpha_composite(glow, (cx - m, cy - m))
        # --- сфера (рисуем с 3x суперсэмплингом для гладких краёв) ---
        k = 3
        ob = (R + int(6 * s)) * 2
        orb = Image.new("RGBA", (ob * k, ob * k), (0, 0, 0, 0))
        od = ImageDraw.Draw(orb)
        oc = ob * k // 2
        rr = R * k
        od.ellipse((oc - rr, oc - rr, oc + rr, oc + rr), fill=(9, 12, 22, 238),
                   outline=c1 + (150,), width=int(1.2 * s * k))
        # вращающиеся дуги
        ra = int((R - 5 * s) * k)
        a1 = (t * 210) % 360
        a2 = (-t * 150) % 360
        wa = max(2, int(2.4 * s * k))
        od.arc((oc - ra, oc - ra, oc + ra, oc + ra), a1, a1 + 110, fill=c1 + (235,), width=wa)
        od.arc((oc - ra, oc - ra, oc + ra, oc + ra), a1 + 180, a1 + 225, fill=c1 + (120,), width=wa)
        rb = int((R - 10 * s) * k)
        od.arc((oc - rb, oc - rb, oc + rb, oc + rb), a2, a2 + 70, fill=c2 + (210,), width=max(2, wa - k))
        # центр — по состоянию
        self._draw_core(od, oc, k, s, t, c1, c2)
        orb = orb.resize((ob, ob), Image.LANCZOS)
        img.alpha_composite(orb, (cx - ob // 2, cy - ob // 2))
        # --- плашка с текстом: только когда без неё не понять, что делать ---
        # (ошибка / «нужно настроить»); в обычной работе — один круг с анимацией
        if self.state in LABEL_STATES or getattr(self, "label", False):
            self._draw_label(img, cx - R - int(12 * s), cy, c1)
        return img

    def _draw_core(self, d, oc, k, s, t, c1, c2):
        st = self.state
        if st == "listen":
            lv = list(self.rec.levels)[-5:] if self.rec else [0] * 5
            order = [lv[1], lv[3], lv[4], lv[2], lv[0]]      # громкое — в центре
            for i in range(5):
                tgt = order[i] if i < len(order) else 0
                self._bars[i] += (tgt - self._bars[i]) * 0.45
            bw, gap = 3.2 * s * k, 2.6 * s * k
            x0 = oc - (5 * bw + 4 * gap) / 2
            for i, v in enumerate(self._bars):
                hh = (4 + 20 * v + 1.5 * math.sin(t * 6 + i)) * s * k
                x = x0 + i * (bw + gap)
                col = tuple(int(a + (b - a) * (i / 4.0)) for a, b in zip(c1, c2)) + (255,)
                d.rounded_rectangle((x, oc - hh / 2, x + bw, oc + hh / 2), radius=bw / 2, fill=col)
        elif st in ("warm", "recog", "think"):
            rad = 9 * s * k
            for i in range(3):
                ang = t * (4.5 if st == "think" else 3.0) + i * 2 * math.pi / 3
                x, y = oc + rad * math.cos(ang), oc + rad * math.sin(ang)
                r = (2.6 + 0.8 * math.sin(t * 5 + i)) * s * k
                col = (c1 if i else c2) + (255,)
                d.ellipse((x - r, y - r, x + r, y + r), fill=col)
            r0 = (3 + 1.2 * math.sin(t * 4)) * s * k
            d.ellipse((oc - r0, oc - r0, oc + r0, oc + r0), fill=(255, 255, 255, 220))
        elif st in ("copied", "answer"):
            # в буфер обмена (не вставлено) — значок планшета с зажимом «проявляется» снизу вверх
            p = min(1.0, (time.time() - self.t_state) / 0.28)
            u = s * k
            w, h = 8.5 * u, 11 * u
            top = oc - h + 1.5 * u
            d.rounded_rectangle((oc - w, top, oc + w, oc + h), radius=2.5 * u,
                                outline=c1 + (255,), width=int(2.6 * u))
            d.rounded_rectangle((oc - 4 * u, top - 2.5 * u, oc + 4 * u, top + 2.5 * u), radius=1.5 * u,
                                fill=c1 + (255,))
            for i, yy in enumerate((-2.5, 2.0, 6.5)):
                if p > i / 3.0:
                    ww = (4.5 if i < 2 else 2.5) * u
                    d.line((oc - 4.5 * u, oc + yy * u, oc - 4.5 * u + 2 * ww, oc + yy * u),
                           fill=(c2 if st == "answer" else c1) + (230,), width=int(2 * u))
        elif st == "pasted":
            p = min(1.0, (time.time() - self.t_state) / 0.28)
            pts = [(-8, 0), (-2.5, 6), (9, -7)]
            pts = [(oc + x * s * k, oc + y * s * k) for x, y in pts]
            if p < 0.45:
                q = p / 0.45
                seg = [pts[0], (pts[0][0] + (pts[1][0] - pts[0][0]) * q, pts[0][1] + (pts[1][1] - pts[0][1]) * q)]
            else:
                q = (p - 0.45) / 0.55
                seg = [pts[0], pts[1], (pts[1][0] + (pts[2][0] - pts[1][0]) * q, pts[1][1] + (pts[2][1] - pts[1][1]) * q)]
            d.line(seg, fill=c1 + (255,), width=int(3.4 * s * k), joint="curve")
        elif st in ("nothing", "cancel"):
            w = 8 * s * k
            d.line((oc - w, oc, oc + w, oc), fill=c1 + (255,), width=int(3 * s * k))
        elif st == "done":
            # torrent finished: the arrow drops into a tray with a small bounce, then a ring
            # closes around the orb and a single soft wave spreads out
            p = time.time() - self.t_state
            u = s * k
            w = max(2, int(2.8 * u))
            d.line([(oc - 9 * u, oc + 1.5 * u), (oc - 9 * u, oc + 8 * u), (oc + 9 * u, oc + 8 * u),
                    (oc + 9 * u, oc + 1.5 * u)], fill=c1 + (255,), width=w, joint="curve")
            q = min(1.0, p / 0.5)
            fall = (1 - q) ** 3                                    # ease-out
            dip = math.sin(min(1.0, (p - 0.5) / 0.22) * math.pi) * 1.8 * u if p > 0.5 else 0.0
            y = oc - 1.5 * u - 17 * u * fall + dip
            a = int(255 * min(1.0, q * 2.5))
            d.line((oc, y - 9 * u, oc, y + 3 * u), fill=c2 + (a,), width=w)
            d.line([(oc - 5 * u, y - 2 * u), (oc, y + 3 * u), (oc + 5 * u, y - 2 * u)],
                   fill=c2 + (a,), width=w, joint="curve")
            ring = (p - 0.6) / 0.45
            if ring > 0:
                rr = oc - 7.5 * u
                d.arc((oc - rr, oc - rr, oc + rr, oc + rr), -90, -90 + 360 * min(1.0, ring),
                      fill=c1 + (255,), width=max(2, int(2.2 * u)))
            wave = (p - 1.05) / 0.7
            if 0 < wave < 1:
                rw = oc - 7.5 * u + 5 * u * wave
                d.ellipse((oc - rw, oc - rw, oc + rw, oc + rw), outline=c2 + (int(200 * (1 - wave)),),
                          width=max(1, int(1.6 * u)))
        elif st in ("on", "off"):
            # key script switched: a toggle switch whose knob snaps to its side in 0.12 s
            u = s * k
            q = min(1.0, (time.time() - self.t_state) / 0.12)
            q = 1 - (1 - q) ** 3                                   # ease-out
            on = st == "on"
            tw, th = 11 * u, 6.5 * u
            box = (oc - tw, oc - th, oc + tw, oc + th)
            if on:
                d.rounded_rectangle(box, radius=th, fill=c1 + (255,))
            else:
                d.rounded_rectangle(box, radius=th, outline=c1 + (255,), width=max(2, int(2 * u)))
            span = tw - th
            x = oc + (span * (2 * q - 1) if on else span * (1 - 2 * q))
            r = th - 2.2 * u
            d.ellipse((x - r, oc - r, x + r, oc + r), fill=((255, 255, 255) if on else c1) + (255,))
        elif st == "started":
            # a download began: arrows keep dropping into the tray, no ring (that means done)
            u = s * k
            w = max(2, int(2.8 * u))
            d.line([(oc - 9 * u, oc + 1.5 * u), (oc - 9 * u, oc + 8 * u), (oc + 9 * u, oc + 8 * u),
                    (oc + 9 * u, oc + 1.5 * u)], fill=c1 + (255,), width=w, joint="curve")
            q = (time.time() - self.t_state) % 1.0
            y = oc - 13 * u + 11.5 * u * q
            a = int(255 * min(1.0, q * 5, (1 - q) * 5))
            d.line((oc, y - 9 * u, oc, y + 3 * u), fill=c2 + (a,), width=w)
            d.line([(oc - 5 * u, y - 2 * u), (oc, y + 3 * u), (oc + 5 * u, y - 2 * u)],
                   fill=c2 + (a,), width=w, joint="curve")
        else:                                                  # error / setup
            d.line((oc, oc - 9 * s * k, oc, oc + 2 * s * k), fill=c1 + (255,), width=int(3.4 * s * k))
            r = 2.2 * s * k
            d.ellipse((oc - r, oc + 6 * s * k - r, oc + r, oc + 6 * s * k + r), fill=c1 + (255,))

    def _draw_label(self, img, right, cy, c1):
        s = self.s
        title = self.title or ""
        sub = self.sub or ""
        d = ImageDraw.Draw(img)
        maxw = right - int(10 * s)
        sub = self._fit(d, sub.replace("\n", " "), self.f_sub, maxw - int(28 * s))
        title = self._fit(d, title, self.f_title, maxw - int(28 * s))
        tw = max(d.textlength(title, font=self.f_title), d.textlength(sub, font=self.f_sub) if sub else 0)
        pw = int(tw + 28 * s)
        ph = int((46 if sub else 32) * s)
        x1, y0 = right, cy - ph // 2
        x0 = x1 - pw
        d.rounded_rectangle((x0, y0, x1, y0 + ph), radius=int(12 * s), fill=(9, 12, 22, 225),
                            outline=c1 + (90,), width=max(1, int(s)))
        # тонкий «HUD»-акцент слева
        d.rounded_rectangle((x0 + int(6 * s), y0 + int(9 * s), x0 + int(8.5 * s), y0 + ph - int(9 * s)),
                            radius=int(2 * s), fill=c1 + (230,))
        tx = x0 + int(16 * s)
        if sub:
            d.text((tx, y0 + int(6 * s)), title, font=self.f_title, fill=(236, 240, 247, 255))
            d.text((tx, y0 + int(25 * s)), sub, font=self.f_sub, fill=(150, 160, 178, 255))
        else:
            d.text((tx, y0 + int(7 * s)), title, font=self.f_title, fill=(236, 240, 247, 255))

    @staticmethod
    def _fit(d, text, font, maxw):
        if not text or d.textlength(text, font=font) <= maxw:
            return text
        while text and d.textlength(text + "…", font=font) > maxw:
            text = text[:-1]
        return text + "…"

    def _blit(self, img):
        W, H = img.size
        a = img.split()[3]
        prem = img.convert("RGBa")                              # premultiplied alpha
        r, g, b, _ = prem.split()
        data = Image.merge("RGBA", (b, g, r, a)).tobytes()      # BGRA для DIB
        if self._dc is None or self._dc[3] != (W, H):
            self._free_dc()
            bmi = BITMAPINFOHEADER()
            bmi.biSize = ctypes.sizeof(BITMAPINFOHEADER)
            bmi.biWidth, bmi.biHeight = W, -H
            bmi.biPlanes, bmi.biBitCount = 1, 32
            mdc = g32.CreateCompatibleDC(None)
            bits = ctypes.c_void_p()
            hbm = g32.CreateDIBSection(mdc, ctypes.byref(bmi), 0, ctypes.byref(bits), None, 0)
            old = g32.SelectObject(mdc, hbm)
            self._dc = (mdc, hbm, old, (W, H), bits)
        mdc, _hbm, _old, _sz, bits = self._dc
        ctypes.memmove(bits, data, len(data))
        x, y = self._pos()
        blend = BLENDFUNCTION(0, 0, int(round(255 * self.alpha)), 1)
        sdc = u32.GetDC(None)
        try:
            u32.UpdateLayeredWindow(self.hwnd, sdc, ctypes.byref(wintypes.POINT(x, y)),
                                    ctypes.byref(SIZE(W, H)), mdc, ctypes.byref(wintypes.POINT(0, 0)),
                                    0, ctypes.byref(blend), ULW_ALPHA)
        finally:
            u32.ReleaseDC(None, sdc)

    def _free_dc(self):
        if self._dc:
            mdc, hbm, old, _sz, _bits = self._dc
            g32.SelectObject(mdc, old)
            g32.DeleteObject(hbm)
            g32.DeleteDC(mdc)
            self._dc = None

    # ---- запасной вариант без Pillow: простая плашка tk ----
    def _show_fallback(self, state, title, sub, clickable):
        fb = getattr(self, "_fb", None)
        if fb is None:
            fb = tk.Toplevel(self.root)
            fb.overrideredirect(True)
            fb.attributes("-topmost", True)
            fb.attributes("-alpha", 0.93)
            fb.configure(bg="#0b0f1a")
            self._fb_lbl = tk.Label(fb, bg="#0b0f1a", fg="#e8ecf4", font=("Segoe UI Semibold", 10),
                                    justify="left", padx=14, pady=8)
            self._fb_lbl.pack()
            self._fb = fb
        col = "#%02x%02x%02x" % STATE_COLORS.get(state, STATE_COLORS["listen"])[0]
        self._fb_lbl.configure(text="● " + title + ("\n" + sub if sub else ""), fg=col)
        fn = getattr(self, "_click_fn", None) or self.on_click
        self._fb_lbl.bind("<Button-1>", lambda e: (fn(), fb.withdraw()) if clickable else None)
        fb.update_idletasks()
        x, y = self._pos_fb(fb)
        fb.geometry("+%d+%d" % (x, y))
        fb.deiconify()
        if state in HIDE_AFTER:
            self.root.after(int(HIDE_AFTER[state] * 1000), fb.withdraw)

    def _pos_fb(self, fb):
        rc = wintypes.RECT()
        u32.SystemParametersInfoW(SPI_GETWORKAREA, 0, ctypes.byref(rc), 0)
        return rc.right - fb.winfo_reqwidth() - 8, rc.bottom - fb.winfo_reqheight() - 8


# ---------------------------------------------------------------------------
#  Сессия (одно нажатие горячей клавиши)
# ---------------------------------------------------------------------------
class Session:
    def __init__(self, fg):
        self.fg = fg
        self.t0 = time.time()
        self.rec = None
        self.probe = None
        self.probe_thr = None
        self.runner = None
        self.cancelled = False


CONSOLE_CLASSES = {"ConsoleWindowClass", "CASCADIA_HOSTING_WINDOW_CLASS", "mintty",
                   "PseudoConsoleWindow"}


class VoiceController:
    _history_epoch = 0

    def __init__(self, app, get_lang, log, local_dir):
        global LANG_GET
        LANG_GET = get_lang
        self.draft = None               # черновик настроек, пока открыто окно (см. begin_edit)
        self.app = app
        self.root = app.root
        self.log = log
        self.dir = local_dir
        self.whisper = ve.WhisperLocal(os.path.join(local_dir, "whisper"), log)
        self.overlay = Overlay(self.root, self.open_settings, log)
        self.state = "idle"
        self.sess = None
        self._q = queue.Queue()
        self._pumping = False
        self._hk_ok = False
        self.win = None
        self.dl = None                  # {"done":..,"total":..,"err":..,"model":..}
        vs.CLIP_HWND = app.msg_hwnd
        self._arm_t = 0.0
        self._capture_dlg = None
        self.hook = vs.KeyHook(log)
        self.hook.hk_id = "voice"     # per-program rules: vs.HOTKEY_EXCLUDE
        self.hook.start()
        self.register_hotkey()
        self.history_file = os.path.join(local_dir, "voice_history.json")
        self._hist_lock = threading.Lock()
        self._remove_audio_temps()
        self.history = self._history_load()     # [{"t","text","how","raw"}], старые первыми
        self.hist_win = None
        self.share = None
        self._p = self._pbg = None
        self._migrate()
        self.apply_share()
        app.on_wake(self._hook_loop)    # hook events wake it (no 20 ms polling)
        self.root.after(60000, self._idle_tick)
        self.root.after(4000, self._apply_whisper)

    # ---- настройки ----
    def get(self, k):
        """Draft-aware: for the settings window and its test button only. Runtime code
        (dictation, hotkey, share server) uses get_live, so unsaved edits do nothing."""
        src = self.draft if self.draft is not None else self.app.settings.get("voice", {})
        v = src.get(k, DEFAULTS[k])
        return vs.unprotect(v) if k in SECRET_KEYS else v

    def get_live(self, k):
        """Saved setting, ignoring an open settings draft."""
        v = self.app.settings.get("voice", {}).get(k, DEFAULTS[k])
        return vs.unprotect(v) if k in SECRET_KEYS else v

    def set(self, k, v, save=True):
        v = vs.protect(v) if (k in SECRET_KEYS and v) else v
        if self.draft is not None:            # окно настроек открыто — только черновик
            self.draft[k] = v
            return
        d = self.app.settings.setdefault("voice", {})
        d[k] = v
        if save:
            self.app._set_setting("voice", d)

    def set_live(self, k, v):
        """Write a saved setting from runtime code (tk thread), even while the settings
        window is open; an open draft gets the same value so Save does not undo it."""
        v = vs.protect(v) if (k in SECRET_KEYS and v) else v
        d = self.app.settings.setdefault("voice", {})
        d[k] = v
        self.app._set_setting("voice", d)
        if self.draft is not None:
            self.draft[k] = v

    # ---- черновик: правки из окна применяются только по «Сохранить» ----
    def begin_edit(self):
        self.draft = dict(self.app.settings.get("voice", {}))

    def discard(self):
        self.draft = None
        self.win = None
        self.hook.capture = False

    def commit(self):
        new, self.draft = self.draft, None
        self.win = None
        self.hook.capture = False
        if new is None:
            return
        old = dict(self.app.settings.get("voice", {}))
        self.app._set_setting("voice", new)
        self.register_hotkey()
        if any(old.get(k) != new.get(k) for k in
               ("share_enabled", "share_port", "share_token", "cc_path", "cc_model")):
            self.apply_share()
        if any(old.get(k) != new.get(k) for k in ("w_model", "lang", "w_threads", "stt")):
            self.whisper.stop()
        self._apply_whisper()
        self.log("voice settings saved")

    # ---- горячая клавиша (низкоуровневый хук, см. voice_sys.KeyHook) ----
    # A single modifier held this long starts the recording: Settings -> Hotkeys, in ms
    # (user 2026-12-02: «задержку можно было в настройках выставлять с точностью до миллисекунд»).
    @property
    def ARM_DELAY(self):
        try:
            ms = int(self.get_live("arm_ms"))
        except (TypeError, ValueError):
            ms = DEFAULTS["arm_ms"]
        return max(0, min(ms, ARM_MS_MAX)) / 1000.0

    def register_hotkey(self):
        self.hook.configure(self.get_live("hk_mods"), self.get_live("hk_vk"), self.get_live("enabled"))
        self.hook.mask_taps = self.get_live("mode") == "toggle"
        self.hook.arm_delay = self.ARM_DELAY
        self._hk_ok = bool(self.hook._hook)
        self.log("voice hotkey %s (%s) hook=%s" % (
            vs.hotkey_label(self.get_live("hk_mods"), self.get_live("hk_vk")), self.get_live("mode"),
            "ok" if self._hk_ok else "FAILED"))
        return self._hk_ok

    def unregister_hotkey(self):
        self.hook.configure(self.get_live("hk_mods"), self.get_live("hk_vk"), False)

    def on_hotkey(self, wparam):
        return False            # RegisterHotKey больше не используется

    def _hook_loop(self):
        # разбираем события хука здесь, в обычном таймере tk (никогда из колбэка)
        try:
            while True:
                try:
                    ev = self.hook.events.get_nowait()
                except queue.Empty:
                    break
                self._on_key_event(ev)
        except Exception:
            self.log("voice key loop:\n" + traceback.format_exc())

    def _arm_check(self, t):
        """A single modifier held for ARM_DELAY starts the recording (one-shot timer per press)."""
        try:
            if self.state != "arming" or self._arm_t != t:
                return
            left = self.ARM_DELAY - (time.time() - t)
            if left > 0:
                self.root.after(max(1, int(left * 1000) + 1), lambda: self._arm_check(t))
                return
            self.state = "idle"
            self._start()
            self.log("voice: started %d ms after the press (set %d ms)" % (
                (time.time() - t) * 1000, self.ARM_DELAY * 1000))
        except Exception:
            self.log("voice arm check:\n" + traceback.format_exc())

    def _on_key_event(self, ev):
        kind = ev[0]
        if kind in ("captured", "capture_cancel"):
            self._capture_done(ev)
            return
        toggle = self.get_live("mode") == "toggle"
        single = self.hook.modifier_only
        if kind == "press":
            if toggle and not single:
                if self.state == "idle":
                    self._start()
                elif self.state == "recording":
                    self._stop_recording()
            elif not toggle and self.state == "idle":
                if single:
                    self.state, self._arm_t = "arming", time.time()
                    t = self._arm_t
                    self.root.after(int(self.ARM_DELAY * 1000) + 1, lambda: self._arm_check(t))
                else:
                    self._start()
        elif kind == "release":
            if toggle:
                if single:                    # одиночный модификатор: «тап» = старт/стоп
                    if self.state == "idle":
                        self._start()
                    elif self.state == "recording":
                        self._stop_recording()
            elif self.state == "arming":
                self.state = "idle"           # коротко нажали — это не запись
            elif self.state == "recording":
                self._stop_recording()
        elif kind in ("chord", "chord_release"):
            if self.state == "arming":
                self.state = "idle"
            elif self.state == "recording" and not toggle:
                self._cancel(silent=True)     # это было обычное сочетание (RCtrl+C…)
        elif kind == "esc":
            if self.state == "recording":
                self._cancel()

    # ---- проверка готовности ----
    def _setup_problem(self):
        """Короткое описание того, что не настроено (или None)."""
        if self.get_live("stt") == "local":
            if not self.whisper.is_installed(self.get_live("w_model")):
                return V("o_need_model")
        elif not self.get_live("stt_url"):
            return V("o_setup")
        llm = self.get_live("llm")
        if llm == "claude_code" and not ve.find_claude(self.get_live("cc_path")):
            return V("o_need_llm")
        if llm == "remote" and not (self.get_live("rm_url") and self.get_live("rm_key")):
            return V("o_need_llm")
        if llm == "anthropic" and not self.get_live("an_key"):
            return V("o_need_llm")
        if llm == "openai" and not self.get_live("oa_url"):
            return V("o_need_llm")
        return None

    # ---- запись ----
    def _start(self):
        problem = self._setup_problem()
        if problem:
            self.overlay.show("setup", problem, V("o_click"), clickable=True)
            self.log("voice: setup needed: %s" % problem)
            return
        fg = vs.user32.GetForegroundWindow()
        s = Session(fg)
        s.rec = vs.Recorder(self.get_live("mic"))
        if not s.rec.start():
            self.log("voice: mic failed %s" % s.rec.error)
            self.overlay.show("error", V("o_err_mic"), V("o_err_mic_sub"))
            return
        self.sess = s
        self.state = "recording"
        self.hook.recording = True
        self.overlay.show("listen", V("o_listen"), V("o_listen_sub", "0:00"), rec=s.rec)
        # пока человек говорит: смотрим, что в фокусе/выделено, и прогреваем движки
        s.probe_thr = threading.Thread(target=self._probe, args=(s,), daemon=True)
        s.probe_thr.start()
        threading.Thread(target=self._prewarm, args=(s,), daemon=True).start()
        self._ensure_pump()
        self.root.after(40, self._hold_poll)

    def _probe(self, s):
        try:
            s.probe = vs.uia_probe(s.fg)
        except Exception as ex:
            s.probe = {"editable": None, "selection": None, "error": repr(ex)}

    def _gm_key(self):
        """Gemini key for the fast path ("" = fast path off): own key, or the one the
        Claude-sharing PC handed out. Off for 5 min after a quota / key error."""
        if not self.get_live("gm_on") or time.time() < getattr(self, "_gm_cool", 0):
            return ""
        g = self.get_live
        return g("gm_key") or (g("gm_key_rm") if g("llm") == "remote" else "")

    def _cloud_stt_on(self):
        """Fast mode with a Groq or Gemini key (cooldowns ignored): the local Whisper is
        then only a fallback, started for the request that needs it and stopped soon
        after (user 2026-11-17: «не должен работать Whisper ведь мы используем уже Groq
        для распознавания»; it held ~1.1 GB of RAM all the time)."""
        g = self.get_live
        if not g("gm_on"):
            return False
        remote = g("llm") == "remote"
        return bool(g("gq_key") or g("gm_key") or (remote and (g("gq_key_rm") or g("gm_key_rm"))))

    def _whisper_policy(self):
        """keep-warm only without a cloud engine; with one, unload after 60 s idle."""
        cloud = self._cloud_stt_on()
        self.whisper.keep = bool(self.get_live("w_keep")) and not cloud
        self.whisper.IDLE_STOP = 60 if cloud else ve.WhisperLocal.IDLE_STOP
        return cloud

    def _gq_key(self, use="stt"):
        """Groq key for the fast path ("" = off): own key or the Claude PC's one.
        `use` = "stt" or "llm": each has its own cooldown (see _gq_failed)."""
        g = self.get_live
        if not g("gm_on") or time.time() < getattr(self, "_gq_cool_" + use, 0):
            return ""
        return g("gq_key") or (g("gq_key_rm") if g("llm") == "remote" else "")

    def _gq_failed(self, use, ex):
        """Cooldown after a Groq error: 429 = honour Retry-After (else 60 s), so a spent
        quota does not cost failed round-trips on every dictation; another 4xx (bad key,
        bad request) = 5 min. Network errors and 5xx: none, the next dictation retries."""
        code = getattr(ex, "code", None)
        if code == 429:
            try:
                wait = min(float(getattr(ex, "retry_after", None) or 60), 24 * 3600)
            except (TypeError, ValueError):
                wait = 60
        elif code is not None and 400 <= code < 500:
            wait = 300
        else:
            return
        setattr(self, "_gq_cool_" + use, time.time() + max(wait, 1))

    def _gm_fetch(self):
        """Client PC without its own keys: ask the Claude-sharing PC for its Gemini / Groq
        keys, every 30 min (a key the server no longer gives out is dropped here too).
        Runs on a worker thread: the result is saved on the tk thread via a "call"."""
        g = self.get_live
        if (not g("gm_on") or (g("gm_key") and g("gq_key"))
                or g("llm") != "remote" or not (g("rm_url") and g("rm_key"))):
            return
        if time.time() < getattr(self, "_gm_fetch_at", 0):
            return
        self._gm_fetch_at = time.time() + 1800
        try:
            ks = ve.remote_keys(ve.remote_base(g("rm_url")), g("rm_key"))
        except Exception as ex:
            self.log("voice: key fetch: %s" % ex)
            return
        for name, setting in (("gemini", "gm_key_rm"), ("groq", "gq_key_rm")):
            k = ks.get(name) or ""
            if k != (g(setting) or ""):
                # saved settings, not the draft: Cancel in Settings must not lose it
                self._post("call", fn=lambda st=setting, v=k: self.set_live(st, v))
                self.log("voice: %s key %s the Claude PC" % (
                    name, "received from" if k else "withdrawn by"))

    def _prewarm(self, s):
        try:
            self._gm_fetch()
            # with a Groq key the LLM step goes to Groq first: no `claude -p` up front
            # (it would be killed unused); _llm starts one only if Groq fails
            if self.get_live("llm") == "claude_code" and not self._gq_key("llm"):
                spf = ve.write_prompt_file(os.path.join(ve.scratch_dir(), "system_prompt.txt"),
                                           self._system_prompt())
                s.runner = ve.ClaudeCode(ve.find_claude(self.get_live("cc_path")), self.get_live("cc_model"),
                                         spf, os.path.join(ve.scratch_dir(), "cwd"), self.log)
                if not s.cancelled:
                    s.runner.start()
                    if s.cancelled:               # the pipeline ended while it started
                        s.runner.cancel()
            elif self.get_live("llm") == "remote":
                ve.remote_warm(ve.remote_base(self.get_live("rm_url")), self.get_live("rm_key"),
                               self._system_prompt())
            if self.get_live("stt") == "local" and not self._cloud_stt_on():
                self.whisper.ensure_server(self.get_live("w_model"), self.get_live("lang"))
        except Exception as ex:
            self.log("voice prewarm: %r" % ex)

    def _hold_poll(self):
        s = self.sess
        if self.state != "recording" or s is None:
            return
        if self.get_live("mode") == "hold" and not self.hook.hotkey_held():
            s.lost_key = getattr(s, "lost_key", 0) + 1
            if s.lost_key > 10:               # отпускание не пришло (экран блокировки и т.п.)
                self._stop_recording()
                return
        else:
            s.lost_key = 0
        d = s.rec.duration
        if d > REC_MAX_S:
            self.log("voice: recording reached the %d s limit, stopped" % REC_MAX_S)
            self._stop_recording()
            return
        sub = V("o_listen_sub", "%d:%02d" % (int(d) // 60, int(d) % 60))
        if d > REC_MAX_S - REC_WARN_S:
            self.overlay.update(sub=sub, title=V("o_rec_end", max(1, int(REC_MAX_S - d) + 1)), label=True)
        else:
            self.overlay.update(sub=sub)
        self.root.after(40, self._hold_poll)

    def _cancel(self, silent=False):
        s = self.sess
        s.cancelled = True
        s.rec.stop()
        if s.runner:
            s.runner.cancel()
        self.state = "idle"
        self.hook.recording = False
        self.sess = None
        if silent:
            self.overlay.hide(0)
        else:
            self.overlay.show("cancel", V("o_cancel"))

    def _stop_recording(self):
        s = self.sess
        self.hook.recording = False
        s.rec.stop()
        dur, peak = s.rec.duration, s.rec.peak_rms
        self.log("voice: recorded %.2fs peak=%.4f" % (dur, peak))
        if dur < 0.35 or peak < 0.003:
            s.cancelled = True
            if s.runner:
                s.runner.cancel()
            self.state = "idle"
            self.sess = None
            self.overlay.show("nothing", V("o_nothing"))
            return
        self.state = "busy"
        warm = (self.get_live("stt") == "local" and not self.whisper.alive()
                and not self._gm_key() and not self._gq_key())
        self.overlay.show("warm" if warm else "recog", V("o_warm") if warm else V("o_recog"))
        threading.Thread(target=self._pipeline, args=(s,), daemon=True).start()
        self._ensure_pump()

    # ---- очередь рабочий поток -> tk ----
    def _post(self, kind, **kw):
        self._q.put((kind, kw))

    def _ensure_pump(self):
        if not self._pumping:
            self._pumping = True
            self.root.after(30, self._pump)

    def _pump(self):
        try:
            while True:
                try:
                    kind, kw = self._q.get_nowait()
                except queue.Empty:
                    break
                try:
                    if kind == "stage":
                        self.overlay.show(kw["state"], kw["title"], kw.get("sub", ""))
                        if kw.get("label"):
                            self.overlay.update(label=True)
                    elif kind == "final":
                        # state first: whatever fails below, the hotkey must work again
                        self.state = "idle"
                        self.sess = None
                        self.overlay.show(kw["state"], kw["title"], kw.get("sub", ""),
                                          clickable=kw.get("clickable", False))
                        self._history_refresh()
                        if kw.get("label"):
                            self.overlay.update(label=True)
                    elif kind == "call":
                        kw["fn"]()
                    elif kind == "test":
                        cb = kw.get("cb")
                        if cb:
                            cb(kw.get("text", ""))
                except Exception:
                    if kind == "final":
                        self.state, self.sess = "idle", None
                    self.log("voice pump (%s):\n%s" % (kind, traceback.format_exc()))
        finally:
            # always either reschedule or clear _pumping: a dead pump would leave the
            # dictation "busy" for good
            try:
                again = (self.state != "idle" or not self._q.empty()
                         or getattr(self, "_test_running", False))
                if again:
                    self.root.after(40, self._pump)
            except Exception:
                again = False
            if not again:
                self._pumping = False

    # ---- конвейер ----
    def _system_prompt(self, g=None):
        g = g or self.get_live
        return ve.system_prompt(g("p_dict").strip() or None, g("p_edit").strip() or None)

    def _stt(self, wav, duration=0.0):
        g = self.get_live
        lang = g("lang")
        if g("stt") == "local":
            return self.whisper.transcribe(wav, g("w_model"), lang, vocab_cut(ve.glossary_stt(g("stt_prompt"))),
                                           duration if g("w_fast") else 0.0)
        return ve.cloud_transcribe(wav, g("stt_url"), g("stt_key"), g("stt_model"),
                                   lang, vocab_cut(ve.glossary_stt(g("stt_prompt"))))

    def _llm_fast(self, text, runner=None):
        """Groq first (~0.5-1 s), the configured LLM when Groq fails."""
        qk = self._gq_key("llm")
        if qk:
            t = time.time()
            try:
                out = ve.openai_ask(ve.GROQ_URL, qk, ve.GROQ_LLM, self._system_prompt(), text,
                                    timeout=12 + len(text) / 500.0, extra=ve.GROQ_LLM_EXTRA)
                if out.strip():
                    if runner:
                        runner.cancel()
                    self.log("voice: groq llm %.1fs" % (time.time() - t))
                    return out
                self.log("voice: groq llm returned nothing")
            except ve.VoiceError as ex:
                self._gq_failed("llm", ex)
                self.log("voice: groq llm failed (%.1fs): %s" % (time.time() - t, ex))
        return self._llm(text, runner)

    def _llm(self, text, runner=None, g=None):
        """g: settings getter; the settings test button passes the draft-aware get."""
        g = g or self.get_live
        sp = self._system_prompt(g)
        p = g("llm")
        if p == "claude_code":
            if runner is None:
                spf = ve.write_prompt_file(os.path.join(ve.scratch_dir(), "system_prompt.txt"), sp)
                runner = ve.ClaudeCode(ve.find_claude(g("cc_path")), g("cc_model"),
                                       spf, os.path.join(ve.scratch_dir(), "cwd"), self.log)
            return runner.ask(text)
        if p == "remote":
            return ve.openai_ask(ve.remote_base(g("rm_url")), g("rm_key"), ve.SHARE_MODEL_ID, sp, text)
        if p == "anthropic":
            return ve.anthropic_ask(g("an_key"), g("an_model"), sp, text)
        return ve.openai_ask(g("oa_url"), g("oa_key"), g("oa_model"), sp, text)

    def _clipboard_selection(self, fg):
        """Запасной способ узнать выделение, если UIA не сказал: Ctrl+Insert
        (в отличие от Ctrl+C не шлёт SIGINT в терминалах) + проверка, что буфер
        изменился. Буфер потом возвращаем как был."""
        if vs.class_name(fg) in CONSOLE_CLASSES:
            return ""
        snap = vs.clip_snapshot()
        if snap is None:
            return ""          # clipboard busy: it could not be restored afterwards
        if vs.user32.GetForegroundWindow() != fg:
            return ""          # focus moved on: Ctrl+Insert would go to another window
        seq = vs.clip_seq()
        vs.send_combo([vs.VK_CONTROL], vs.VK_INSERT)
        end = time.time() + 0.45
        while time.time() < end and vs.clip_seq() == seq:
            time.sleep(0.015)
        if vs.clip_seq() == seq:
            return ""
        time.sleep(0.03)
        txt = vs.clip_get_text() or ""
        meta = vs.clip_get_format("vscode-editor-data") or b""
        if b'"isFromEmptySelection":true' in meta.replace(b" ", b""):
            txt = ""                               # VS Code копирует строку при пустом выделении
        vs.clip_restore(snap)
        return txt

    @staticmethod
    def _audio_identity(path):
        # os.replace installs a different file even when the clock has not
        # advanced. Keep a JSON-stable list, including the Windows file index.
        st = os.stat(path)
        return [st.st_ino, st.st_mtime_ns, st.st_size]

    def _replace_capture(self, tmp, path):
        # Caller holds _hist_lock. Rename on the same volume preserves the
        # file index stored in history, including entries from older versions.
        if not os.path.exists(path):
            os.replace(tmp, path)
            return
        oldest = None
        for name in AUDIO_ARCHIVE:
            slot = os.path.join(os.path.dirname(path), name)
            try:
                stamp = os.stat(slot).st_mtime_ns
            except FileNotFoundError:
                break
            if oldest is None or stamp < oldest[0]:
                oldest = stamp, slot
        else:
            slot = oldest[1]
        os.replace(path, slot)
        try:
            os.replace(tmp, path)
        except OSError:
            os.replace(slot, path)
            raise

    def _remove_audio_temps(self):
        ok = True
        for name in AUDIO_FILES:
            try:
                os.remove(os.path.join(os.path.dirname(self.history_file), name + ".tmp"))
            except FileNotFoundError:
                pass
            except OSError as ex:
                self.log("voice: audio temp cleanup failed: %r" % ex)
                ok = False
        return ok

    def _keep_audio(self, rec, wav, epoch):
        """Save the full capture before recognition, even if STT later fails.
        Keep the existing long-recording slot independent of short dictations."""
        saved = {}
        if not self.get_live("history"):
            return saved
        for name in AUDIO_FILES:
            if name == "voice_last_long.wav" and rec.sent_duration < 60:
                continue
            path = os.path.join(os.path.dirname(self.history_file), name)
            tmp = path + ".tmp"
            try:
                if name == "voice_last.wav":
                    rec.save_original(tmp)
                else:
                    with open(tmp, "wb") as f:
                        f.write(wav)
                with self._hist_lock:
                    if epoch == self._history_epoch and self.get_live("history"):
                        if name == "voice_last.wav":
                            self._replace_capture(tmp, path)
                        else:
                            os.replace(tmp, path)
                        saved[name] = self._audio_identity(path)
            except Exception as ex:
                self.log("voice: saving %s failed: %r" % (name, ex))
            finally:
                try:
                    os.remove(tmp)
                except FileNotFoundError:
                    pass
                except OSError as ex:
                    self.log("voice: audio temp cleanup failed: %r" % ex)
        return saved

    def _remove_audio(self, saved=None):
        # Only app-owned names. A rotated capture still has its original
        # identity, even though its name is no longer voice_last.wav.
        ok = True
        for name in AUDIO_FILES + AUDIO_ARCHIVE:
            key = "voice_last.wav" if name in AUDIO_ARCHIVE else name
            path = os.path.join(os.path.dirname(self.history_file), name)
            try:
                if saved is None or (key in saved and saved[key] == self._audio_identity(path)):
                    os.remove(path)
            except FileNotFoundError:
                pass
            except OSError as ex:
                self.log("voice: removing %s failed: %r" % (name, ex))
                ok = False
        return ok

    def _check_gaps(self, rec, parts, trs, timings):
        """Return a replacement or a warning. Never retry through a cloud service."""
        checking = False
        try:
            first, _ = rec.speech_span()
            for index, (part, original, segments) in enumerate(zip(parts, trs, timings)):
                # Recorder writes a 44-byte PCM header and CHUNK bytes per RMS frame.
                count = (len(part) - 44 + rec.CHUNK - 1) // rec.CHUNK
                levels = rec.chunk_rms[first:first + count]
                first += count
                gap = vr.detect(original, segments, levels)
                if not gap:
                    continue
                checking = True
                self._post("stage", state="recog", title=V("o_recheck"), label=True)
                t = time.monotonic()
                local = vr.transcribe(self.whisper.dir, part, gap)
                fixed = vr.merge(original, gap, local) if local else None
                self.log("voice: local gap check %.1f-%.1fs in %.1fs repaired=%s"
                         % (gap.start, gap.end, time.monotonic() - t, bool(fixed)))
                if not fixed:
                    return None, V("o_gap")
                patched = list(trs)
                patched[index] = fixed
                return ve.clean_transcript(" ".join(patched)), V("o_repaired")
        except Exception as ex:
            # A missing local model or invalid timing metadata must not lose the transcript.
            self.log("voice: local gap check failed: " + type(ex).__name__)
        return None, V("o_gap") if checking else ""

    def _pipeline(self, s):
        t0 = time.time()
        text = ""
        audio = {}
        epoch = self._history_epoch
        try:
            wav = s.rec.wav_bytes()
            audio = self._keep_audio(s.rec, wav, epoch)
            self.log("voice: after trim %.2fs" % s.rec.sent_duration)
            gm_clean = None
            heard = False
            qk = self._gq_key("stt")
            if qk:
                # Whisper's prompt limit is 224 tokens: a longer vocabulary gets a 400
                vocab = vocab_cut(ve.glossary_stt(self.get_live("stt_prompt")))
                try:
                    dur = getattr(s.rec, "sent_duration", 0.0)
                    # Groq takes at most 25 MB (~13 min): longer speech goes in 10-min pieces
                    parts = s.rec.wav_parts(STT_PART_S) if dur > STT_PART_S else [wav]
                    trs, timings = [], []
                    lang = self.get_live("lang")
                    for part in parts:
                        segments = [] if lang == "ru" and dur >= 12 else None
                        trs.append(ve.cloud_transcribe(part, ve.GROQ_URL, qk, ve.GROQ_STT,
                                                       lang, vocab,
                                                       timeout=6 + min(dur, STT_PART_S) / 10,
                                                       home=LANG_GET(), segments=segments))
                        timings.append(segments)
                    if len(parts) > 1:
                        self.log("voice: groq stt in %d parts" % len(parts))
                    transcript = " ".join(t.strip() for t in trs)
                    self.log("voice: before cleanup %d chars" % len(transcript))
                    text, heard = ve.clean_transcript(transcript), True
                    self.log("voice: groq stt %.1fs -> %d chars" % (time.time() - t0, len(text)))
                except ve.VoiceError as ex:
                    self._gq_failed("stt", ex)
                    self.log("voice: groq stt failed (%.1fs): %s" % (time.time() - t0, ex))
            # Gemini takes the audio inline (request cap ~20 MB): long speech goes to Whisper
            gk = None if heard or getattr(s.rec, "sent_duration", 0.0) > STT_PART_S else self._gm_key()
            if gk:
                try:
                    tr, gm_clean = ve.gemini_hear(wav, gk, self.get_live("gm_model"), self.get_live("lang"),
                                                  ve.glossary_stt(self.get_live("stt_prompt")), log=self.log)
                    text = ve.clean_transcript(tr)
                    self.log("voice: gemini %.1fs -> %d chars" % (time.time() - t0, len(text)))
                except ve.VoiceError as ex:
                    gm_clean = None
                    if str(ex).startswith("HTTP 4"):
                        self._gm_cool = time.time() + 300
                    self.log("voice: gemini failed (%.1fs), local stt: %s" % (time.time() - t0, ex))
            if gm_clean is None and not heard:
                text = ve.clean_transcript(self._stt(wav, getattr(s.rec, "sent_duration", 0.0)))
                self.log("voice: stt %.1fs -> %d chars" % (time.time() - t0, len(text)))   # сам текст в лог не пишем
            if not text:
                if s.runner:
                    s.runner.cancel()
                self._post("final", state="nothing", title=V("o_nothing"))
                return
            if s.probe_thr:
                s.probe_thr.join(1.5)
            probe = s.probe or {}
            vs.wait_modifiers_released(1.5)
            sel = probe.get("selection")
            if sel is None:
                sel = self._clipboard_selection(s.fg)
            sel = sel if sel and sel.strip() else None
            editable = probe.get("editable")
            if not editable:
                _focus, caret = vs.caret_info(s.fg)
                if caret and editable is None:
                    editable = True
            self.log("voice: probe uia=%s ctrl=%s cls=%r editable=%s sel=%d"
                     % (probe.get("uia"), probe.get("ctrl"), probe.get("cls"), editable,
                        len(sel or "")))
            glossary = self.get_live("stt_prompt")
            original = text
            repair_note = ""
            if heard and not sel and dur >= 12 and lang == "ru" and not ve.transform_requested(text):
                target = vs.caret_info(s.fg)
                fixed, repair_note = self._check_gaps(s.rec, parts, trs, timings)
                if fixed:
                    text = fixed
                if repair_note:
                    if s.cancelled or getattr(self, "sess", s) is not s:
                        return
                    # A local decode can take tens of seconds. If the user
                    # changed fields, deliver to clipboard instead of typing.
                    editable = bool(editable and target[0] and target == vs.caret_info(s.fg))
            text = ve.glossary_fix(text, glossary)
            answer, warn = False, ""
            if repair_note:
                # The local replacement stays local. Don't run another cleanup
                # or treat any newly heard instruction as a spoken command.
                result = text
                if s.runner:
                    s.runner.cancel()
            elif not sel and not ve.transform_requested(text) and (
                    not self.get_live("cleanup") or gm_clean):
                if gm_clean and self.get_live("cleanup"):
                    result, answer = ve.split_answer(gm_clean)
                else:
                    result = text
                if s.runner:
                    s.runner.cancel()
            else:
                self._post("stage", state="think", title=V("o_think"), sub=text)
                t1 = time.time()
                try:
                    raw = self._llm_fast(ve.user_message(text, sel, glossary), s.runner)
                    result, answer = ve.split_answer(raw)
                    self.log("voice: llm %.1fs answer=%s" % (time.time() - t1, answer))
                except ve.VoiceError as ex:
                    if sel:
                        raise
                    self.log("voice: llm failed, raw text: %s" % ex)
                    result, warn = text, V("o_raw")
            if not sel:
                if not answer and not ve.transform_requested(text):
                    result = ve.restore_glossary(text, result, glossary)
                reason = ve.cleanup_rejection(text, result, answer)
                if reason:
                    self.log("voice: cleanup rejected (%s), using transcript" % reason)
                    result, answer, warn = text, False, V("o_original")
            if not result.strip():
                self._post("final", state="nothing", title=V("o_nothing"))
                return
            how = self._deliver(s, result, bool(editable) and not answer,
                                typing_ok=not answer and not bool(repair_note))
            if answer:
                how = "answer"
            history_source = original if repair_note else text
            self._history_add(result, how, raw=history_source if history_source.strip() != result.strip() else "",
                              audio=audio, epoch=epoch)
            title = {"pasted": V("o_pasted"), "copied": V("o_copied_paste"), "answer": V("o_answer")}[how]
            if repair_note:
                self._post("final", state=how, title=repair_note, sub=title, label=True)
            else:
                self._post("final", state=how, title=warn or title, sub=result)
            self.log("voice: done %s in %.1fs" % (how, time.time() - s.t0))
        except ve.VoiceError as ex:
            msg = str(ex)
            self.log("voice error: %s" % msg)
            if text:
                self._history_add(text, "error", audio=audio, epoch=epoch)     # распознанное не теряем
            if msg in ("model_missing", "claude_missing"):
                self._post("final", state="setup", title=V("o_setup"), sub=V("o_click"), clickable=True)
            else:
                self._post("final", state="error", title=V("o_err"), sub=msg, clickable=True)
        except Exception as ex:
            self.log("voice pipeline crash:\n" + traceback.format_exc())
            if text:
                self._history_add(text, "error", audio=audio, epoch=epoch)
            self._post("final", state="error", title=V("o_err"), sub=repr(ex)[:120], clickable=True)
        finally:
            s.cancelled = True        # a prewarm still starting its runner kills it itself
            if s.runner:
                s.runner.cancel()

    def _deliver(self, s, text, editable, typing_ok=True):
        fg_now = vs.user32.GetForegroundWindow()
        # games draw their own text fields (no UIA edit, no caret) and may ignore
        # Ctrl+V: type the text straight into them as Unicode keystrokes
        if typing_ok and fg_now == s.fg and vs.process_exe(vs.window_pid(fg_now)) in TYPE_INTO_EXES:
            if vs.type_text(text.strip()):
                return "pasted"
            self.log("voice: typing into the game rejected (elevated?) -> copied")
        # в терминал многострочный текст не вставляем: каждая строка, кроме
        # последней, тут же ВЫПОЛНЯЕТСЯ как команда — только в буфер
        if "\n" in text.strip() and vs.class_name(fg_now) in CONSOLE_CLASSES:
            editable = False
        if self.get_live("autopaste") and editable and fg_now == s.fg:
            restore = self.get_live("restore_clip")
            snap = vs.clip_snapshot() if restore else None
            if not vs.clip_set_text(text, exclude_history=restore):
                raise ve.VoiceError("clipboard busy")
            seq = vs.clip_seq()
            time.sleep(0.04)
            if not vs.send_combo([vs.VK_CONTROL], vs.VK_V):
                # Ctrl+V не доставлен (окно с правами администратора — UIPI):
                # текст остаётся в буфере, старое содержимое НЕ возвращаем
                self.log("voice: SendInput rejected (elevated window?) -> copied")
                vs.clip_set_text(text)
                return "copied"
            if restore and snap is not None:
                def put_back():
                    time.sleep(0.8)                # дать приложению забрать текст
                    if vs.clip_seq() == seq:       # никто не менял буфер за это время
                        vs.clip_restore(snap)
                threading.Thread(target=put_back, daemon=True).start()
            return "pasted"
        if not vs.clip_set_text(text):
            raise ve.VoiceError("clipboard busy")
        return "copied"

    def _migrate(self):
        v = self.app.settings.get("voice") or {}
        # 1.3.2: «Claude на другом ПК» был пресетом OpenAI-совместимых
        if v.get("llm") == "openai" and v.get("oa_preset") == "hdcontainer":
            self.set("llm", "remote", save=False)
            self.set("rm_url", self.get_live("oa_url"), save=False)
            self.set("rm_key", self.get_live("oa_key"), save=False)
            self.set("oa_preset", "openai", save=False)
            self.set("oa_url", DEFAULTS["oa_url"], save=False)
            self.set("oa_model", DEFAULTS["oa_model"], save=False)
        # 1.17.0 (user ruling: nothing stays in memory unless it is used): the local model is
        # no longer kept loaded; it starts while you speak and leaves after a few idle minutes.
        # Switched off once here; Settings can still turn it on.
        if v and not v.get("m117_keep_off"):
            if v.get("w_keep"):
                self.log("voice: 1.17.0 -> the Whisper model is loaded only when used")
            self.set("w_keep", False, save=False)
            self.set("m117_keep_off", True, save=False)
        # 1.22.2 (user ruling 2026-12-20: «по дефолту поставь русский язык. Никто никогда не
        # будет диктовать ничего не на русском языке»): auto-detection misheard short phrases
        # as random languages, so "auto" becomes Russian once; Settings can change it back.
        if v and not v.get("m1222_lang_ru"):
            if v.get("lang", "auto") == "auto":
                self.set("lang", "ru", save=False)
                self.log("voice: 1.22.2 -> dictation language Russian instead of auto")
            self.set("m1222_lang_ru", True, save=False)
        # раздавать Claude Code может только тот ПК, где он есть
        if v.get("share_enabled") and not ve.find_claude(self.get_live("cc_path")):
            self.set("share_enabled", False, save=False)
            self.log("voice: share disabled — no Claude Code on this PC")
        if v:
            self.app._set_setting("voice", self.app.settings.get("voice", {}))

    # ---- «Поделиться Claude Code» (сервер для других ПК) ----
    def apply_share(self):
        if self.share:
            self.share.stop()
            self.share = None
        if not self.get_live("share_enabled"):
            return
        if not self.get_live("share_token"):
            self.set("share_token", ve.new_token())
        pool = ve.WarmPool(lambda: ve.find_claude(self.get_live("cc_path")), lambda: self.get_live("cc_model"),
                           self.log)
        try:
            port = int(self.get_live("share_port"))
        except (TypeError, ValueError):
            port = DEFAULTS["share_port"]
        self.share = ve.ShareServer(pool, self.get_live("share_token"), port, self.log)
        self.share.shared_keys = lambda: {"gemini": self.get_live("gm_key"), "groq": self.get_live("gq_key")}
        self.share.start()

    # ---- Whisper: держать модель в памяти, число потоков ----
    def _apply_whisper(self):
        if self._whisper_policy() and self.whisper.alive():
            self.log("whisper-server: cloud speech recognition is on -> stop the resident server")
            threading.Thread(target=self.whisper.stop, daemon=True).start()
        try:
            self.whisper.threads = int(self.get_live("w_threads") or 0)
        except (TypeError, ValueError):
            self.whisper.threads = 0
        if (self.whisper.keep and self.get_live("enabled") and self.get_live("stt") == "local"
                and not self.whisper.alive() and self.whisper.is_installed(self.get_live("w_model"))):
            threading.Thread(target=self._warm_whisper, daemon=True).start()

    def _warm_whisper(self):
        try:
            self.whisper.ensure_server(self.get_live("w_model"), self.get_live("lang"))
        except Exception as ex:
            self.log("whisper keep-warm: %r" % ex)

    # =======================================================================
    #  История диктовок: последние результаты, чтобы потерянный текст
    #  (вставился не туда, затёрся в буфере) можно было скопировать снова
    # =======================================================================
    def _history_load(self):
        try:
            with open(self.history_file, "r", encoding="utf-8") as f:
                d = json.load(f)
            return [e for e in d if isinstance(e, dict) and e.get("text")] if isinstance(d, list) else []
        except Exception:
            return []

    def _history_save(self):
        tmp = self.history_file + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self.history, f, ensure_ascii=False)
            os.replace(tmp, self.history_file)
        except Exception as ex:
            self.log("voice history save: %r" % ex)

    def _history_add(self, text, how, raw="", audio=None, epoch=None):
        # зовётся из потока обработки — под замком; окно истории обновится само
        if not self.get_live("history") or not (text or "").strip():
            return
        with self._hist_lock:
            if epoch is not None and epoch != self._history_epoch:
                return
            entry = {"t": time.time(), "text": text, "how": how, "raw": raw or ""}
            if audio:
                entry["audio"] = audio
            self.history.append(entry)
            del self.history[:-HISTORY_MAX]
            self._history_save()
        # окно истории обновит _pump при событии "final" (root.after из чужого
        # потока звать нельзя)

    def _history_removed(self, ok):
        self._history_refresh()
        if not ok:
            from tkinter import messagebox
            messagebox.showwarning(V("hist_menu"), V("hist_busy"), parent=self.hist_win)

    def _history_delete(self, entry):
        ok = True
        with self._hist_lock:
            if entry in self.history:
                if isinstance(entry.get("audio"), dict):
                    ok = self._remove_audio(entry["audio"])
                if ok:
                    self.history.remove(entry)
            self._history_save()
        self._history_removed(ok)

    def _history_clear(self):
        if not self.app._ask_yesno(V("hist_menu"), V("hist_clear_q")):
            return
        with self._hist_lock:
            self._history_epoch += 1
            self.history = []
            ok = self._remove_audio()
            ok = self._remove_audio_temps() and ok
            self._history_save()
        self._history_removed(ok)

    def _history_refresh(self):
        w = self.hist_win
        if w and w.winfo_exists():
            try:
                self._history_fill()
            except Exception as ex:
                self.log("voice history refresh: %r" % ex)

    def open_history(self):
        if self.hist_win and self.hist_win.winfo_exists():
            self.hist_win.lift()
            self.hist_win.focus_force()
            return
        main = __import__("__main__")
        C = lambda n, d: getattr(main, n, d)
        sf, sf2, bg = C("COL_SURFACE", "#232427"), C("COL_SURFACE2", "#2d2e31"), C("COL_BG", "#1b1b1d")
        tx, dim, bd, ac = C("COL_TEXT", "#e6e8ea"), C("COL_TEXT_DIM", "#9aa0a6"), C("COL_BORDER", "#2a2b2c"), C("COL_ACCENT", "#4c8bf5")
        win = self.app._dialog(V("hist_menu"), 600, 560)
        win.resizable(True, True)
        win.minsize(420, 320)
        win.attributes("-topmost", False)
        self.hist_win = win
        self._hc = {"sf": sf, "sf2": sf2, "bg": bg, "tx": tx, "dim": dim, "bd": bd, "ac": ac}

        top = tk.Frame(win, bg=sf)
        top.pack(fill="x", padx=16, pady=(14, 6))
        self._hist_q = tk.StringVar()
        ent = tk.Entry(top, textvariable=self._hist_q, font=("Segoe UI", 10), bg=bg, fg=tx,
                       insertbackground=tx, relief="flat", highlightthickness=1,
                       highlightbackground=bd, highlightcolor=ac)
        ent.pack(side="left", fill="x", expand=True, ipady=5)
        ent.insert(0, V("hist_search"))
        ent.configure(fg=dim)

        def focus_in(_e):
            if ent.get() == V("hist_search"):
                ent.delete(0, "end")
                ent.configure(fg=tx)

        def focus_out(_e):
            if not ent.get():
                ent.insert(0, V("hist_search"))
                ent.configure(fg=dim)
        ent.bind("<FocusIn>", focus_in)
        ent.bind("<FocusOut>", focus_out)
        self._hist_q.trace_add("write", lambda *a: self._history_fill())
        self.app._ghost_btn(top, V("hist_clear"), self._history_clear).pack(side="left", padx=(8, 0))

        box = tk.Frame(win, bg=sf)
        box.pack(fill="both", expand=True, padx=(16, 8), pady=(0, 12))
        cv = tk.Canvas(box, bg=sf, highlightthickness=0, bd=0)
        sb = self.app._dark_scrollbar(box, cv)
        sb.pack(side="right", fill="y")
        cv.pack(side="left", fill="both", expand=True)
        body = tk.Frame(cv, bg=sf)
        wid = cv.create_window((0, 0), window=body, anchor="nw")
        body.bind("<Configure>", lambda e: cv.configure(scrollregion=cv.bbox("all")))
        cv.bind("<Configure>", lambda e: (cv.itemconfigure(wid, width=e.width), self._history_rewrap(e.width)))
        win.bind("<MouseWheel>", lambda e: cv.yview_scroll(int(-e.delta / 120) * 3, "units"))
        win.bind("<Escape>", lambda e: win.destroy())
        self._hist_cv, self._hist_body = cv, body
        self._hist_labels = []
        self._history_fill()
        win.focus_force()

    def _history_rewrap(self, width):
        for lb in self._hist_labels:
            try:
                lb.configure(wraplength=max(200, width - 150))
            except Exception:
                pass

    def _history_fill(self):
        body, c = self._hist_body, self._hc
        for w in body.winfo_children():
            w.destroy()
        self._hist_labels = []
        q = self._hist_q.get().strip().lower()
        if q == V("hist_search").lower():
            q = ""
        with self._hist_lock:
            items = list(reversed(self.history))
        if q:
            items = [e for e in items if q in (e.get("text", "") + " " + e.get("raw", "")).lower()]
        if not items:
            tk.Label(body, text=V("hist_empty") if not q else V("hist_nomatch"), bg=c["sf"],
                     fg=c["dim"], font=("Segoe UI", 10)).pack(pady=40)
            return
        how_txt = {"pasted": V("o_pasted"), "copied": V("o_copied"), "answer": V("o_answer"),
                   "error": V("hist_raw")}
        wrap = max(200, self._hist_cv.winfo_width() - 150)
        for e in items:
            card = tk.Frame(body, bg=c["sf2"])
            card.pack(fill="x", pady=(0, 8), padx=(0, 4))
            head = tk.Frame(card, bg=c["sf2"])
            head.pack(fill="x", padx=12, pady=(8, 2))
            when = time.strftime("%d.%m %H:%M", time.localtime(e.get("t", 0)))
            tk.Label(head, text=when + "   " + how_txt.get(e.get("how"), ""), bg=c["sf2"],
                     fg=c["dim"], font=("Segoe UI", 9)).pack(side="left")
            x = tk.Label(head, text="✕", bg=c["sf2"], fg=c["dim"], font=("Segoe UI", 10), cursor="hand2")
            x.pack(side="right")
            x.bind("<Button-1>", lambda _ev, e=e: self._history_delete(e))
            cb = self.app._accent_btn(head, V("copy"), lambda e=e: self._history_copy(e["text"]))
            cb.configure(padx=10, pady=3, font=("Segoe UI", 9))
            cb.pack(side="right", padx=(0, 10))
            full = e.get("text", "")
            shown = full if len(full) <= 700 else full[:700].rstrip() + " …"
            lb = tk.Label(card, text=shown, bg=c["sf2"], fg=c["tx"], font=("Segoe UI", 10),
                          justify="left", anchor="w", wraplength=wrap, cursor="hand2")
            lb.pack(fill="x", padx=12, pady=(0, 8 if not e.get("raw") else 2))
            lb.bind("<Double-Button-1>", lambda _ev, t=full: self._history_copy(t))
            self._hist_labels.append(lb)
            if e.get("raw"):
                raw = e["raw"]
                rl = tk.Label(card, text=V("hist_raw_lbl") + " " + (raw if len(raw) <= 300 else raw[:300] + " …"),
                              bg=c["sf2"], fg=c["dim"], font=("Segoe UI", 9), justify="left",
                              anchor="w", wraplength=wrap, cursor="hand2")
                rl.pack(fill="x", padx=12, pady=(0, 8))
                rl.bind("<Double-Button-1>", lambda _ev, t=raw: self._history_copy(t))
                self._hist_labels.append(rl)
        self._hist_cv.yview_moveto(0)

    def _history_copy(self, text):
        if not vs.clip_set_text(text):
            try:
                self.root.clipboard_clear()
                self.root.clipboard_append(text)
            except Exception:
                pass
        self.overlay.show("copied", V("o_copied"))

    def _idle_tick(self):
        try:
            self._whisper_policy()
            self.whisper.idle_check()
        except Exception:
            pass
        self.root.after(60000, self._idle_tick)

    def shutdown(self):
        try:
            self.hook.stop()
            if self.share:
                self.share.stop()
            if self.sess and self.sess.runner:
                self.sess.runner.cancel()
            self.whisper.stop()
            self.overlay.destroy()
        except Exception as ex:
            self.log("voice shutdown: %r" % ex)

    # =======================================================================
    #  Окно настроек
    # =======================================================================
    def open_settings(self):
        self.app._open_settings("voice")

    def notify(self, state, title, sub="", on_click=None, _tries=0):
        """Show a message from another feature on the dictation indicator. It never
        interrupts a dictation: while one is running (or its result is still on
        screen) the message waits."""
        if state in INSTANT_STATES:
            # never queue: replace the notice on screen at once; only a running dictation
            # holds it back, and then only the newest one waits (older ones are dropped)
            self._instant_gen = getattr(self, "_instant_gen", 0) + 1
            return self._notify_instant(self._instant_gen, state, title, sub, on_click, 0)
        busy = self.state != "idle" or self.overlay._ticking
        if busy and _tries < 600:
            self.root.after(1000, lambda: self.notify(state, title, sub, on_click, _tries + 1))
            return
        self.overlay.show(state, title, sub, clickable=on_click is not None, on_click=on_click)

    def _notify_instant(self, gen, state, title, sub, on_click, tries):
        if gen != getattr(self, "_instant_gen", 0):
            return                                   # a newer press superseded this one
        if self.state != "idle" and tries < 600:
            self.root.after(200, lambda: self._notify_instant(gen, state, title, sub, on_click, tries + 1))
            return
        self.overlay.show(state, title, sub, clickable=on_click is not None, on_click=on_click)

    def build_into(self, parent, win):
        """Нарисовать вкладку «Голосовой ввод» внутри общего окна настроек."""
        main = __import__("__main__")
        C = lambda n, d: getattr(main, n, d)
        self.c_bg, self.c_sf, self.c_sf2 = C("COL_BG", "#1b1b1d"), C("COL_SURFACE", "#232427"), C("COL_SURFACE2", "#2d2e31")
        self.c_bd, self.c_hv, self.c_ac = C("COL_BORDER", "#2a2b2c"), C("COL_HOVER", "#303236"), C("COL_ACCENT", "#4c8bf5")
        self.c_tx, self.c_dim, self.c_err = C("COL_TEXT", "#e6e8ea"), C("COL_TEXT_DIM", "#9aa0a6"), C("COL_DANGER", "#ff453a")
        self.win = win
        cv = tk.Canvas(parent, bg=self.c_sf, highlightthickness=0, bd=0)
        sb = self.app._dark_scrollbar(parent, cv)
        sb.pack(side="right", fill="y")
        cv.pack(side="left", fill="both", expand=True)
        body = tk.Frame(cv, bg=self.c_sf)
        wid = cv.create_window((0, 0), window=body, anchor="nw")
        body.bind("<Configure>", lambda e: cv.configure(scrollregion=cv.bbox("all")))
        cv.bind("<Configure>", lambda e: cv.itemconfigure(wid, width=e.width))
        win.bind("<MouseWheel>", lambda e: cv.yview_scroll(int(-e.delta / 120) * 3, "units"))
        self._cv, self._body = cv, body
        self._build()
        self._poll_gen = getattr(self, "_poll_gen", 0) + 1   # one poll loop per shown tab
        self._dl_poll(self._poll_gen)

    def _rebuild(self):
        y = self._cv.yview()[0]
        for w in self._body.winfo_children():
            w.destroy()
        self._build()
        self._body.update_idletasks()
        self._cv.configure(scrollregion=self._cv.bbox("all"))
        self._cv.yview_moveto(y)

    # ---- мелкие виджеты ----
    PAD = 24

    # Виджеты рисуются в «текущий контейнер» self._p с фоном self._pbg: это либо
    # само тело окна, либо карточка настроек выбранного варианта (см. _panel).
    def _px(self, indent=0):
        base = 14 if self._p is not self._body else self.PAD
        return (base + indent, base)

    def _h(self, text):
        tk.Label(self._body, text=text, bg=self.c_sf, fg=self.c_tx, font=("Segoe UI Semibold", 11)).pack(
            anchor="w", padx=self.PAD, pady=(20, 6))

    def _note(self, text, fg=None, pady=(0, 4), indent=0):
        lb = tk.Label(self._p, text=text, bg=self._pbg, fg=fg or self.c_dim, font=("Segoe UI", 9),
                      justify="left", wraplength=500 - indent, anchor="w")
        lb.pack(anchor="w", fill="x", padx=self._px(indent), pady=pady)
        return lb

    def _check(self, text, key, on_change=None):
        def setter(v):
            self.set(key, bool(v))
            if on_change:
                on_change(v)
        self.app._setting_check(self._body, text, bool(self.get(key)), setter, self.PAD)

    def _radio(self, options, key, panels=None):
        """panels: {value: (заголовок, функция-построитель)} — карточка под выбранным вариантом."""
        cur = self.get(key)
        for val, label in options:
            row = tk.Frame(self._p, bg=self._pbg)
            row.pack(fill="x", padx=self._px(), pady=2)
            on = (val == cur)
            dot = tk.Label(row, text="◉" if on else "○", bg=self._pbg,
                           fg=self.c_ac if on else self.c_dim, font=("Segoe UI Symbol", 12), cursor="hand2")
            dot.pack(side="left", anchor="n")
            # отступ — через padx, а не пробелами: тогда перенесённая строка
            # начинается ровно под первой, а не под кружком
            lb = tk.Label(row, text=label, bg=self._pbg, fg=self.c_tx if on else self.c_dim,
                          font=("Segoe UI", 10), cursor="hand2", justify="left", wraplength=470, anchor="w")
            lb.pack(side="left", fill="x", padx=(8, 0), pady=(2, 0))

            def pick(_e=None, v=val):
                self.set(key, v)
                self._rebuild()
            dot.bind("<Button-1>", pick)
            lb.bind("<Button-1>", pick)
            if on and panels and val in panels:
                title, build = panels[val]
                with self._panel(title):
                    build()

    class _PanelCtx:
        def __init__(self, ctl, title):
            self.ctl, self.title = ctl, title

        def __enter__(self):
            c = self.ctl
            outer = tk.Frame(c._body, bg=c.c_sf2)
            outer.pack(fill="x", padx=(c.PAD + 26, c.PAD), pady=(4, 8))
            tk.Frame(outer, bg=c.c_ac, width=3).pack(side="left", fill="y")
            inner = tk.Frame(outer, bg=c.c_sf2)
            inner.pack(side="left", fill="both", expand=True, pady=(10, 12))
            tk.Label(inner, text=self.title, bg=c.c_sf2, fg=c.c_tx, font=("Segoe UI Semibold", 9)).pack(
                anchor="w", padx=14, pady=(0, 4))
            self.saved = (c._p, c._pbg)
            c._p, c._pbg = inner, c.c_sf2
            return inner

        def __exit__(self, *exc):
            self.ctl._p, self.ctl._pbg = self.saved
            return False

    def _panel(self, title):
        """Карточка с настройками выбранного варианта — видно, к чему они относятся."""
        return self._PanelCtx(self, title)

    def _pcheck(self, text, key, note=None):
        """Галочка внутри текущего контейнера (карточки)."""
        row = tk.Frame(self._p, bg=self._pbg)
        row.pack(fill="x", padx=self._px(), pady=(4, 0))
        chk, st, draw = self.app._make_check(row, bool(self.get(key)),
                                             lambda v: self.set(key, bool(v)), bg=self._pbg)
        chk.pack(side="left", anchor="n")
        lb = tk.Label(row, text=text, bg=self._pbg, fg=self.c_tx, font=("Segoe UI", 10), cursor="hand2",
                      justify="left", wraplength=440, anchor="w")
        lb.pack(side="left", fill="x", padx=(8, 0))

        def toggle(_e=None):
            st["v"] = not st["v"]
            draw()
            self.set(key, st["v"])
        lb.bind("<Button-1>", toggle)
        if note:
            self._note(note, pady=(0, 4), indent=28)

    def _entry(self, label, key, secret=False, on_change=None):
        row = tk.Frame(self._p, bg=self._pbg)
        row.pack(fill="x", padx=self._px(), pady=3)
        tk.Label(row, text=label, bg=self._pbg, fg=self.c_dim, font=("Segoe UI", 9)).pack(anchor="w")
        var = tk.StringVar(value=self.get(key) or "")
        ent = tk.Entry(row, textvariable=var, font=("Segoe UI", 10), bg=self.c_bg, fg=self.c_tx,
                       insertbackground=self.c_tx, relief="flat", highlightthickness=1,
                       highlightbackground=self.c_bd, highlightcolor=self.c_ac, show="•" if secret else "")
        ent.pack(fill="x", ipady=4)
        for combo in ("<Control-a>", "<Control-A>"):
            ent.bind(combo, lambda e, en=ent: (en.select_range(0, "end"), "break")[-1])

        def changed(*_):
            self.set(key, var.get().strip())
            if on_change:
                on_change()
        var.trace_add("write", changed)
        return ent

    def _dropdown(self, label, items, key, on_pick=None):
        """items: [(value, text)]"""
        row = tk.Frame(self._p, bg=self._pbg)
        row.pack(fill="x", padx=self._px(), pady=3)
        tk.Label(row, text=label, bg=self._pbg, fg=self.c_dim, font=("Segoe UI", 9)).pack(side="left")
        cur = self.get(key)
        cur_txt = next((t for v, t in items if v == cur), str(cur))
        val = tk.Label(row, text=cur_txt + "   ⌄", bg=self._pbg, fg=self.c_ac, font=("Segoe UI", 10),
                       cursor="hand2")
        val.pack(side="right")

        def pick(v):
            self.set(key, v)
            if on_pick:
                on_pick(v)
            self._rebuild()
        val.bind("<Button-1>", lambda e: self._popup_list(val, items, pick))

    def _popup_list(self, anchor, items, pick):
        pop = tk.Toplevel(self.win)
        pop.overrideredirect(True)
        pop.attributes("-topmost", True)
        pop.configure(bg=self.c_bd)
        fr = tk.Frame(pop, bg=self.c_sf)
        fr.pack(padx=1, pady=1)
        for v, t in items:
            r = tk.Label(fr, text=t, bg=self.c_sf, fg=self.c_tx, font=("Segoe UI", 10), anchor="w",
                         padx=14, pady=5, cursor="hand2")
            r.pack(fill="x")
            r.bind("<Enter>", lambda e, r=r: r.configure(bg=self.c_hv))
            r.bind("<Leave>", lambda e, r=r: r.configure(bg=self.c_sf))
            r.bind("<Button-1>", lambda e, v=v: (pop.destroy(), pick(v)))
        anchor.update_idletasks()
        pop.update_idletasks()
        x = max(0, anchor.winfo_rootx() + anchor.winfo_width() - pop.winfo_reqwidth())
        y = anchor.winfo_rooty() + anchor.winfo_height() + 2
        pop.geometry("+%d+%d" % (x, y))
        pop.focus_force()
        pop.after(200, lambda: pop.winfo_exists() and pop.bind("<FocusOut>", lambda e: pop.destroy()))
        pop.bind("<Escape>", lambda e: pop.destroy())

    def _copy_row(self, label, value, extra=None):
        row = tk.Frame(self._p, bg=self._pbg)
        row.pack(fill="x", padx=self._px(), pady=3)
        tk.Label(row, text=label, bg=self._pbg, fg=self.c_dim, font=("Segoe UI", 9)).pack(anchor="w")
        line = tk.Frame(row, bg=self._pbg)
        line.pack(fill="x")
        ent = tk.Entry(line, font=("Consolas", 10), bg=self.c_bg, fg=self.c_tx, relief="flat",
                       readonlybackground=self.c_bg, highlightthickness=1,
                       highlightbackground=self.c_bd)
        ent.insert(0, value)
        ent.configure(state="readonly")
        ent.pack(side="left", fill="x", expand=True, ipady=4)

        def copy():
            self.root.clipboard_clear()
            self.root.clipboard_append(value)
            btn.configure(text=V("copied"))
            self.root.after(1200, lambda: btn.winfo_exists() and btn.configure(text=V("copy")))
        btn = self.app._accent_btn(line, V("copy"), copy)
        btn.pack(side="left", padx=(8, 0))
        if extra:
            lk = tk.Label(line, text=extra[0], bg=self._pbg, fg=self.c_ac, font=("Segoe UI", 9),
                          cursor="hand2")
            lk.pack(side="left", padx=(10, 0))
            lk.bind("<Button-1>", lambda e: extra[1]())

    def _port_value(self):
        # поле порта пишет в черновик строку на каждое нажатие ("", "8", "87"…) —
        # до нормализации по Enter/потере фокуса int() ронял отрисовку вкладки
        try:
            port = int(str(self.get("share_port")).strip())
            if not 1 <= port <= 65535:
                raise ValueError
        except (TypeError, ValueError):
            port = DEFAULTS["share_port"]
        return port

    def _port_changed(self):
        self.set("share_port", self._port_value())
        self._rebuild()

    def _btn_row(self):
        row = tk.Frame(self._p, bg=self._pbg)
        row.pack(fill="x", padx=self._px(), pady=(6, 2))
        return row

    def _textbox(self, label, key, default, height=5):
        tk.Label(self._body, text=label, bg=self.c_sf, fg=self.c_dim, font=("Segoe UI", 9)).pack(
            anchor="w", padx=self.PAD, pady=(8, 2))
        tb = tk.Text(self._body, height=height, wrap="word", font=("Segoe UI", 9), bg=self.c_bg, fg=self.c_tx,
                     insertbackground=self.c_tx, relief="flat", highlightthickness=1,
                     highlightbackground=self.c_bd, highlightcolor=self.c_ac, padx=6, pady=4)
        tb.pack(fill="x", padx=self.PAD)
        tb.insert("1.0", self.get(key) or default)

        def save(_e=None):
            v = tb.get("1.0", "end").strip()
            self.set(key, "" if v == default.strip() else v)
        tb.bind("<KeyRelease>", save)
        tb.bind("<FocusOut>", save)
        row = self._btn_row()
        lk = tk.Label(row, text=V("reset"), bg=self.c_sf, fg=self.c_ac, font=("Segoe UI", 9), cursor="hand2")
        lk.pack(side="right")
        lk.bind("<Button-1>", lambda e: (self.set(key, ""), tb.delete("1.0", "end"), tb.insert("1.0", default)))

    def _test_row(self):
        row = self._btn_row()
        res = tk.Label(row, text="", bg=self._pbg, fg=self.c_dim, font=("Segoe UI", 9), justify="left",
                       wraplength=360, anchor="w")
        self.app._accent_btn(row, V("test"), lambda: self._test_llm(res)).pack(side="left", anchor="n")
        res.pack(side="left", padx=10, fill="x")

    # ---- содержимое ----
    def _build(self):
        b, a = self._body, self.app
        self._p, self._pbg = b, self.c_sf
        tk.Frame(b, bg=self.c_sf, height=10).pack()
        self._check(V("enable"), "enabled")

        # горячая клавиша
        # the key and its mode (hold / press-press) are in Settings -> Hotkeys

        # микрофон
        self._h(V("sec_mic"))
        mics = [("", V("mic_default"))] + [(n, n) for n in vs.list_mics()]
        self._dropdown(V("sec_mic"), mics, "mic")

        # распознавание
        self._h(V("sec_stt"))
        # fast mode: Groq recognizes and cleans up, Gemini is its backup; the engines
        # below are the fallback when both fail
        self._check(V("gm_on"), "gm_on")
        self._entry(V("gq_key"), "gq_key", secret=True)
        self._entry(V("gm_key"), "gm_key", secret=True)
        self._entry(V("gm_model"), "gm_model")
        langs = [(c, V("lang_auto") if c == "auto" else c) for c in ve.LANGS]

        def stt_local():
            models = [("base", V("m_base")), ("small", V("m_small")),
                      ("large-v3-turbo-q5_0", V("m_turbo"))]
            self._dropdown(V("model"), models, "w_model")
            self._dropdown(V("lang"), langs, "lang")
            m = self.get("w_model")
            row = self._btn_row()
            if self.dl and self.dl.get("model") == m and not self.dl.get("finished"):
                self._dl_label = tk.Label(row, text=V("downloading", 0), bg=self._pbg, fg=self.c_ac,
                                          font=("Segoe UI", 9))
                self._dl_label.pack(side="left")
            elif self.whisper.is_installed(m):
                tk.Label(row, text="✓ " + V("installed"), bg=self._pbg, fg="#34d399",
                         font=("Segoe UI", 9)).pack(side="left")
                lk = tk.Label(row, text=V("delete_model"), bg=self._pbg, fg=self.c_dim,
                              font=("Segoe UI", 9), cursor="hand2")
                lk.pack(side="right")
                lk.bind("<Button-1>", lambda e: (self.whisper.remove_model(m), self._rebuild()))
            else:
                tk.Label(row, text=V("not_installed", ve.WHISPER_MODELS[m]), bg=self._pbg, fg=self.c_dim,
                         font=("Segoe UI", 9)).pack(side="left")
                a._accent_btn(row, V("download"), lambda: self._download(m)).pack(side="right")
                if self.dl and self.dl.get("err") and self.dl.get("model") == m:
                    self._note(V("test_fail", self.dl["err"]), fg=self.c_err)
            self._pcheck(V("w_fast"), "w_fast")
            self._pcheck(V("w_keep"), "w_keep")
            thr = [(0, V("w_thr_auto", ve.default_threads()))] + [(n, str(n)) for n in (2, 4, 6, 8, 12, 16)
                                                                 if n <= (os.cpu_count() or 8)]
            self._dropdown(V("w_threads"), thr, "w_threads")

        def stt_cloud():
            presets = [(p[0], p[1]) for p in ve.STT_PRESETS]

            def on_stt_preset(v):
                p = next(x for x in ve.STT_PRESETS if x[0] == v)
                if p[2]:
                    self.set("stt_url", p[2])
                    self.set("stt_model", p[3])
            self._dropdown(V("preset"), presets, "stt_preset", on_pick=on_stt_preset)
            self._entry(V("url"), "stt_url")
            self._entry(V("key"), "stt_key", secret=True)
            self._entry(V("model"), "stt_model")
            self._dropdown(V("lang"), langs, "lang")

        self._radio([("local", V("stt_local")), ("cloud", V("stt_cloud"))], "stt",
                    {"local": (V("pan_local"), stt_local), "cloud": (V("pan_cloud"), stt_cloud)})

        # LLM
        self._h(V("sec_llm"))
        def llm_cc():
            exe = ve.find_claude(self.get("cc_path"))
            if exe:
                self._note("✓ " + V("cc_found", exe), fg="#34d399")
            else:
                self._note(V("cc_missing"), fg=self.c_err)
            self._entry(V("cc_path"), "cc_path")
            self._entry(V("model_empty_default"), "cc_model")
            self._test_row()

        def llm_remote():
            self._entry(V("remote_url"), "rm_url")
            self._entry(V("share_key"), "rm_key", secret=True)
            self._test_row()

        def llm_api():
            self._entry(V("key"), "an_key", secret=True)
            self._dropdown(V("model"), [(m, m) for m in ve.ANTHROPIC_MODELS], "an_model")
            self._test_row()

        def llm_oai():
            presets = [(p[0], p[1]) for p in ve.LLM_PRESETS]

            def on_llm_preset(v):
                p = next(x for x in ve.LLM_PRESETS if x[0] == v)
                if p[2]:
                    self.set("oa_url", p[2])
                elif self.get("oa_url") in [x[2] for x in ve.LLM_PRESETS if x[2]]:
                    self.set("oa_url", "")        # адрес другого сервиса тут не подходит
                if p[2] or p[3]:
                    self.set("oa_model", p[3])
            self._dropdown(V("preset"), presets, "oa_preset", on_pick=on_llm_preset)
            self._entry(V("url"), "oa_url")
            self._entry(V("key"), "oa_key", secret=True)
            self._entry(V("model"), "oa_model")
            self._test_row()

        self._radio([("claude_code", V("llm_cc")), ("remote", V("llm_remote")),
                     ("anthropic", V("llm_api")), ("openai", V("llm_oai"))], "llm",
                    {"claude_code": (V("pan_cc"), llm_cc), "remote": (V("pan_remote"), llm_remote),
                     "anthropic": (V("llm_api"), llm_api), "openai": (V("pan_oai"), llm_oai)})

        # сервер для других ПК — только там, где есть что раздавать
        if ve.find_claude(self.get("cc_path")) or self.get("share_enabled"):
            self._h(V("sec_share"))

            def toggle_share(v):
                self._rebuild()
            self._check(V("share_enable"), "share_enabled", toggle_share)
            if self.get("share_enabled"):
                with self._panel(V("share_panel")):
                    port = self._port_value()
                    running = self.share and self.share.httpd and self.share.port == int(port)
                    if running and self.share.token == self.get("share_token"):
                        self._note("● " + V("share_on", int(port)), fg="#34d399")
                    elif ve.find_claude(self.get("cc_path")) and not (self.share and self.share.error):
                        self._note(V("share_pending"), fg=self.c_ac)
                    elif self.share and self.share.error:
                        self._note(V("share_err", int(port), self.share.error), fg=self.c_err)
                    elif not ve.find_claude(self.get("cc_path")):
                        self._note(V("share_none"), fg=self.c_err)
                    for ip in ve.local_addresses()[:3]:
                        self._copy_row(V("share_addr"), "http://%s:%s/v1" % (ip, port))
                    self._copy_row(V("share_key"), self.get("share_token"),
                                   extra=(V("share_newkey"), lambda: (self.set("share_token", ve.new_token()),
                                                                      self._rebuild())))
                    pe = self._entry(V("share_port"), "share_port")
                    pe.bind("<FocusOut>", lambda e: self._port_changed())
                    pe.bind("<Return>", lambda e: self._port_changed())

        # поведение
        self._h(V("sec_behavior"))
        self._check(V("cleanup"), "cleanup")
        self._check(V("autopaste"), "autopaste")
        self._check(V("restore"), "restore_clip")

        # история
        self._h(V("hist_menu"))
        self._check(V("hist_keep"), "history")
        self._note(V("hist_audio"), indent=28)
        row = self._btn_row()
        self.app._ghost_btn(row, V("hist_open"), self.open_history).pack(side="left")

        # инструкции
        self._h(V("sec_prompts"))
        self._textbox(V("p_dict"), "p_dict", ve.DEFAULT_DICTATION)
        self._textbox(V("p_edit"), "p_edit", ve.DEFAULT_EDIT)
        self._textbox(V("vocab"), "stt_prompt", "", height=10)
        tk.Frame(b, bg=self.c_sf, height=16).pack()

    # ---- действия окна ----
    def _capture_hotkey(self):
        dlg = self.app._dialog(V("sec_hotkey"), 420, 170)
        # may be called from Settings -> Hotkeys before the voice page ever set the colours
        tk.Label(dlg, text=V("press_combo"), bg=getattr(self, "c_sf", "#232427"), fg=getattr(self, "c_tx", "#e6e8ea"),
                 font=("Segoe UI", 11), justify="center").pack(expand=True)
        self._capture_dlg = dlg
        self.hook.capture = True

        def closed():
            self.hook.capture = False
            self._capture_dlg = None
            try:
                dlg.destroy()
            except Exception:
                pass
        dlg.protocol("WM_DELETE_WINDOW", closed)
        dlg.focus_force()

    def _capture_done(self, ev):
        bad = False
        if ev[0] == "captured":
            mods, vk = ev[1], ev[2]
            # обычная клавиша без модификатора (Enter, пробел, буква) глоталась бы
            # ВО ВСЕЙ системе — разрешаем только сочетания, боковые модификаторы и F-клавиши
            if mods == 0 and vk not in vs.SIDED_MODIFIERS and vk not in PLAIN_HOTKEYS_OK:
                bad = True
            else:
                self.set("hk_mods", mods)
                self.set("hk_vk", vk)
        dlg, self._capture_dlg = self._capture_dlg, None
        if dlg:
            try:
                dlg.destroy()
            except Exception:
                pass
        if self.win:
            self._rebuild()
        getattr(self.app, "_hotkeys_refresh", lambda: None)()
        if bad:
            self.app._info(V("sec_hotkey"), V("hk_plain"))

    def _download(self, model):
        if self.whisper.installing:
            return
        self.dl = {"model": model, "done": 0, "total": 1, "err": None, "finished": False}

        def prog(done, total):
            self.dl["done"], self.dl["total"] = done, max(total, 1)

        def run():
            try:
                self.whisper.install(model, prog)
            except Exception as ex:
                self.dl["err"] = str(ex)[:160]
                self.log("whisper install failed: %r" % ex)
            self.dl["finished"] = True
        self.whisper.installing = True        # before the thread: a second click must not start another
        threading.Thread(target=run, daemon=True).start()
        self._rebuild()

    def _dl_poll(self, gen=None):
        try:
            if gen != getattr(self, "_poll_gen", None) or not self.win or not self.win.winfo_exists():
                return
        except Exception:
            return
        try:
            if self.dl and not self.dl.get("shown_done"):
                if self.dl.get("finished"):
                    self.dl["shown_done"] = True
                    self._rebuild()
                else:
                    lb = getattr(self, "_dl_label", None)
                    if lb and lb.winfo_exists():
                        lb.configure(text=V("downloading", int(100 * self.dl["done"] / self.dl["total"])))
        except Exception:
            pass
        self.win.after(250, lambda: self._dl_poll(gen))

    def _test_llm(self, label):
        label.configure(text=V("testing"), fg=self.c_dim)
        self._test_running = True

        def done_cb(text):
            self._test_running = False
            try:
                ok = not text.startswith("!")
                label.configure(text=text.lstrip("!"), fg="#34d399" if ok else self.c_err)
            except Exception:
                pass

        def run():
            t0 = time.time()
            try:
                out, _ = ve.split_answer(self._llm(ve.user_message(V("test_phrase")), g=self.get))
                msg = "%s\n«%s» → «%s»" % (V("test_ok", time.time() - t0), V("test_phrase"), out[:160])
            except Exception as ex:
                msg = "!" + V("test_fail", str(ex)[:200])
            self._post("test", cb=done_cb, text=msg)
        threading.Thread(target=run, daemon=True).start()
        self._ensure_pump()
