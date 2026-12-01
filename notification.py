import os
from winotify import Notification, audio
from os import getcwd
from buddha_config import ASSISTANT_NAME

def Alert(Text):
    icon_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "image.png")

    toast = Notification(
        app_id=ASSISTANT_NAME,
        title=" Alert ",
        msg=Text,
        duration="long",
        icon=icon_path
    )

    toast.set_audio(audio.Default, loop=False)

    toast.add_actions(label="Click me", launch="https://www.google.com")
    toast.add_actions(label="Dismiss", launch="https://www.google.com")

    toast.show()
