"""Native macOS project Save/Open acceptance on an isolated Actions desktop."""
import json
import os
import secrets
import time
import zipfile
from pathlib import Path

import psutil

from smoke_desktop import wait_project_pixels, wait_saved_project
from native_windows import screenshot


def key(code, flags=0):
    import Quartz
    for down in (True, False):
        event = Quartz.CGEventCreateKeyboardEvent(None, code, down)
        Quartz.CGEventSetFlags(event, flags)
        Quartz.CGEventPost(Quartz.kCGHIDEventTap, event)
    time.sleep(.2)


def activate(pid):
    import AppKit
    from Foundation import NSDate, NSRunLoop
    application = AppKit.NSRunningApplication.runningApplicationWithProcessIdentifier_(pid)
    application.activateWithOptions_(AppKit.NSApplicationActivateIgnoringOtherApps)
    deadline = time.monotonic() + 5
    while not application.isActive() and time.monotonic() < deadline:
        # NSRunningApplication caches changing properties until the main run
        # loop advances; sleeping alone keeps isActive stale after activation.
        NSRunLoop.currentRunLoop().runUntilDate_(NSDate.dateWithTimeIntervalSinceNow_(.1))
    assert application.isActive(), 'The owned Mac application did not become active'
    time.sleep(.5)


def text(value):
    import AppKit
    import Quartz
    clipboard = AppKit.NSPasteboard.generalPasteboard()
    clipboard.clearContents()
    assert clipboard.setString_forType_(value, AppKit.NSPasteboardTypeString)
    key(9, Quartz.kCGEventFlagMaskCommand)


def file_dialog(path, window, output, *, saving=False):
    import re
    import Quartz
    from accept_native_visual import NativeLabels
    labels = NativeLabels(window, output)
    labels.wait('Cancel')
    # Let the Save/Open sheet finish its slide animation on Intel Macs before
    # sending selection/paste keystrokes to the Save As text field.
    time.sleep(1)
    if saving:
        expected_stem = re.sub(r'[^\w]', '', path.stem.lower())
        for attempt in range(3):
            key(0, Quartz.kCGEventFlagMaskCommand)
            text(path.name)
            time.sleep(.5)
            rows, _ = labels.read(None)
            joined = ''.join(re.sub(r'[^\w]', '', row['text'].lower()) for row in rows)
            if expected_stem in joined:
                break
            assert attempt < 2, f'Save As field did not accept {path.name!r}'
    key(5, Quartz.kCGEventFlagMaskCommand | Quartz.kCGEventFlagMaskShift)  # Go to folder
    # The Go-to-folder sheet animates after the keyboard shortcut. Pasting a
    # complete string avoids losing the prefix to that animation on Intel Macs.
    time.sleep(1)
    key(0, Quartz.kCGEventFlagMaskCommand)
    text(str(path.parent if saving else path))
    time.sleep(.5)
    screenshot(window, output / 'mac-path-entered.png')
    key(36)
    time.sleep(1)
    key(36)


def editing(pid, window, close, output):
    import AppKit
    import Quartz
    from PIL import Image
    from accept_native_visual import NativeLabels
    assert os.environ.get('GITHUB_ACTIONS') == 'true'
    env = psutil.Process(pid).environ()
    ready = Path(env['BADSHOP_SMOKE_READY_FILE'])
    root = ready.parent

    def state(**expected):
        deadline = time.monotonic() + 25
        while time.monotonic() < deadline:
            value = json.loads(ready.read_text())
            if all(value.get(k) == v for k, v in expected.items()):
                return value
            time.sleep(.2)
        screenshot(window, output / 'mac-dialog-failure.png')
        raise AssertionError(f'Native Mac state did not reach {expected}: {value}')

    activate(pid)
    if state()['welcome']:
        NativeLabels(window, output).click('Edit a photo')
        state(welcome=False)
    image = root / 'native-input.png'
    Image.new('RGBA', (40, 30), (30, 160, 240, 255)).save(image)
    clipboard = AppKit.NSPasteboard.generalPasteboard()
    clipboard.clearContents()
    assert clipboard.setData_forType_(image.read_bytes(), AppKit.NSPasteboardTypePNG)
    key(9, Quartz.kCGEventFlagMaskCommand)  # Paste
    current = state(unsaved=True)
    pixels = image.read_bytes()
    autosave = root / 'core-data/autosave/session.badshop'
    wait_project_pixels(autosave, current['session_id'], pixels)
    saved = root / 'native-saved.badshop'
    key(1, Quartz.kCGEventFlagMaskCommand)  # Save
    file_dialog(saved, window, output, saving=True)
    state(unsaved=False)
    wait_project_pixels(saved, current['session_id'], pixels)
    reopened = root / 'native-open.badshop'
    identity = secrets.token_hex(8)
    with zipfile.ZipFile(saved) as source, zipfile.ZipFile(reopened, 'w') as target:
        for member in source.infolist():
            data = source.read(member)
            if member.filename == 'session.json':
                document = json.loads(data)
                document['id'] = identity
                document['name'] = 'Native Mac reopened project'
                data = json.dumps(document).encode()
            target.writestr(member, data)
    key(31, Quartz.kCGEventFlagMaskCommand)  # Open
    file_dialog(reopened, window, output)
    state(session_id=identity, unsaved=False)
    wait_project_pixels(autosave, identity, pixels)
    from accept_clipboard import paste_into_browser
    # Compact workspaces reopen on Chat; the Canvas tab reveals its copy control.
    # The v0.4.3 baseline exposes the same Canvas heading in its persistent pane.
    NativeLabels(window, output).click('Canvas')
    NativeLabels(window, output).click('Copy image')
    time.sleep(.5)
    paste_into_browser(pixels, output)
    screenshot(window, output / 'mac-native-open.png')
    (output / 'mac-native-files.json').write_text(json.dumps({
        'status': 'passed', 'saved_session': current['session_id'], 'reopened_session': identity,
        'pixel_bytes_verified': True, 'native_dialogs': ['save', 'open']}, indent=2))
    (output / 'mac-native-project.badshop').write_bytes(reopened.read_bytes())
    close()


def open_existing(pid, window, project, output, *, reject_future=False):
    import Quartz
    from accept_native_visual import NativeLabels
    activate(pid)
    ready = Path(psutil.Process(pid).environ()['BADSHOP_SMOKE_READY_FILE'])
    if json.loads(ready.read_text())['welcome']:
        NativeLabels(window, output).click('Edit a photo')
        time.sleep(1)
    activate(pid)
    key(31, Quartz.kCGEventFlagMaskCommand)
    file_dialog(project, window, output)
    if reject_future:
        NativeLabels(window, output).wait('project schema 999')
    else:
        with zipfile.ZipFile(project) as source:
            identity = json.loads(source.read('session.json'))['id']
        deadline = time.monotonic() + 25
        while time.monotonic() < deadline:
            state = json.loads(ready.read_text())
            if state['session_id'] == identity and not state['unsaved']:
                break
            time.sleep(.2)
        else:
            screenshot(window, output / 'reopen-failed.png')
            raise AssertionError('Mac did not reopen expected saved project')
        wait_saved_project(ready.parent / 'core-data/autosave/session.badshop', project)
