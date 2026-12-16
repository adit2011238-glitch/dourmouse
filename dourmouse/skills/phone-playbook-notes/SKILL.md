---
name: phone-playbook-notes
description: Playbook for Notes on the OnePlus (OnePlus Notes, Google Keep): create, append, find and read a note.
keywords: notes, note, keep, jot, write down, memo, notepad
---
# Notes (com.oneplus.note, or Google Keep com.google.android.keep)

Status: opening and typing into OnePlus Notes is live-tested in phone-usage; edit, search and delete routes are not yet confirmed.

## Routes
1. **New note:** `phone_driver_open "notes"`, `phone_driver_screen`, click "New note" (or the + / add control), click the body
   field, `phone_driver_type_text`. Read the screen back to confirm the text shows.
2. **Append to a note:** open the app, click the note by its title, click at the end of the body, type.
3. **Find a note:** use the Search control, type a word, click the result.
4. **Read a note:** open it and `phone_driver_screen`; the body is in the control tree. Summarise, do not copy private
   content into other places unless asked.
5. **Save:** most versions autosave. If a "Save" or check control is on screen, click it, then go back once.

## Rules
- Plain ASCII in native fields. Longer text types slowly (about 1 s per call): keep notes short or type in chunks.
- Never delete or overwrite a note unless the owner named it. Deleting is a confirmation, not a default.
- Never put passwords, codes or card numbers in a note.

## Traps
- A checklist note has a different body control from a text note: read the screen after creating to see which one opened.
- The keyboard can cover the Save control: press back once to close it, then look again.
