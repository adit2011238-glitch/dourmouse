---
name: phone-playbook-files
description: Playbook for Files on the OnePlus (Android Files / DocumentsUI, OnePlus File Manager): browse folders, find a file, open or share it, never delete without being told.
keywords: files, file, folder, downloads, documents, storage, pdf, manager
---
# Files (com.android.documentsui, or the OnePlus file manager com.oneplus.filemanager)

Status: written from the app's layout; not yet confirmed on this phone.

## Routes
1. **Open:** `phone_driver_open "files"` (picks what is installed).
2. **Browse:** the home screen shows recent files and categories (Downloads, Images, Documents). `phone_driver_screen`, click
   a category or the three-line menu for storage locations.
3. **Find:** use the Search control, type part of the name, click the result. Report the name, folder and size shown.
4. **Open a file:** click it; it opens in the app that handles it. `phone_driver_screen` again: the app in front changed.
5. **Share / copy:** long-press is not available through the tools; use the overflow (three dots) control on the file row.
   Share goes to another app or person: that is a send to the outside, so ask the owner first.

## Hard stops
- Never delete, move to trash, rename or overwrite unless the owner named the file and the action.
- Never open an APK or a file that asks to install something. Never grant "install unknown apps".
- Files from Downloads can hold private documents: report names and sizes, not contents, unless asked.

## Traps
- The first launch shows a permission prompt from Android: it belongs to the owner.
- Thumbnails and list views swap: labels stay the same, coordinates change. Click by words, not by position.
