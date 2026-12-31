"""Automatic setup invoked by the normal Video Screenshot Compiler launcher."""
from __future__ import annotations
import json
import os
from pathlib import Path
import sys

from vsc_mcp.common import APP_DIR, atomic_json, config, save_config
from vsc_mcp import client, speech


def run(emit=print):
    # Migrate prior opt-in defaults once; later deliberate owner changes survive.
    if config().get('speech_setup_version', 0) < 2:
        save_config({'transcription_enabled': True, 'watch_pack_speech': True, 'speech_setup_version': 2})
    client.export_configuration(APP_DIR / 'ai-connection')
    emit('Local MCP connection files prepared automatically.')
    try:
        from vsc_mcp.autofill import register_native_host
        if not os.getenv('VSC_PORTABLE'):
            register_native_host()
            emit('Connection autofill bridge prepared. Load the companion extension once from AI connection.')
    except Exception as exc:
        emit('Connection autofill setup needs attention: ' + str(exc))
    try:
        from vsc_mcp.deploy import install_bridge_dependency
        install_bridge_dependency(emit)
    except Exception as exc:
        emit('Connection dependency setup needs attention: ' + str(exc))
    if not config()['speech_choice']:
        emit('Choose local speech settings in the main window.')
        return True
    try:
        speech.install(emit)
        atomic_json(APP_DIR / 'transcript-state' / 'setup-status.json', {'status': 'ready', 'model': config()['speech_model']})
        return True
    except Exception as exc:
        message = str(exc)
        atomic_json(APP_DIR / 'transcript-state' / 'setup-status.json', {'status': 'error', 'message': message[-2000:]})
        emit('Speech setup did not finish: ' + message)
        emit('VSC will still open. Setup resumes on the next launch; Transcripts also has Retry speech setup.')
        return False


if __name__ == '__main__':
    run(lambda message: print(message, flush=True))
