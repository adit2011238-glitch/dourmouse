---
name: phone-playbook-classroom
description: Playbook for Google Classroom (phone app and classroom.google.com in Chrome): list classes, read assignments and due dates, open an assignment, never submit without the owner.
keywords: classroom, assignment, assignments, homework, due, class, classwork, teacher
---
# Google Classroom (com.google.android.apps.classroom, or classroom.google.com)

Status: written from the app's layout; not yet confirmed on this phone. The app needs the owner signed in already.
The model never signs in.

## Routes
1. **Open:** `phone_driver_open "classroom"` or `phone_driver_open_url classroom.google.com`.
2. **Classes:** the home screen lists class cards as clickable rows. `phone_driver_screen`, click a class by its name.
3. **Stream vs Classwork:** tabs at the bottom (app) or top (web). Assignments and due dates are under Classwork. The
   Stream holds teacher announcements.
4. **To-do:** the "To-do" or "Work" entry on the main menu lists everything assigned, grouped as assigned, missing, done.
5. **Read an assignment:** click it; title, due date, points and instructions are text in the tree. Report title, class
   and due date. Attachments open Drive or Docs: tell the owner before opening them.

## Hard stops
- Never press "Turn in", "Mark as done" or "Unsubmit" unless the owner named that assignment in the request. Submitting
  is visible to the teacher.
- Never post or reply to a comment: those go to real people, so they follow phone.reply_mode (draft only, owner's OK).
- Never type grades, comments or answers on the owner's behalf unless asked for exactly that text.

## Traps
- Due dates are shown relative ("Tomorrow") and absolute on the detail screen: report the absolute one.
- A class with a long name truncates in the list: match on the start of the name.
- Web version: link refs are `w..`; the left drawer hides under a hamburger control.
