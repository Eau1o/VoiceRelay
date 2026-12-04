import logging
import winsound

TONES = {"TYPELESS": (1200, 80), "CHATTERFLY": (600, 80), "denied": (300, 150)}


def play(event):
    try:
        winsound.Beep(*TONES[event])
    except RuntimeError:
        try:
            winsound.MessageBeep()
        except RuntimeError:
            logging.warning("feedback_unavailable")
