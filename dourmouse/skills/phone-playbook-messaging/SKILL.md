---
name: phone-playbook-messaging
description: Playbook for messaging apps on the OnePlus (WhatsApp, Google Messages, Telegram, Signal, Instagram DMs): read a chat, draft a reply, wait for the owner's OK before anything is sent.
keywords: whatsapp, messages, sms, telegram, signal, reply, chat, text, dm, message
---
# Messaging apps on the phone

Applies to com.whatsapp, com.google.android.apps.messaging (Messages), org.telegram.messenger, org.thoughtcrime.securesms
(Signal), com.instagram.android. Status of the routes below: written from how these apps are laid out, NOT yet confirmed
on this phone. A route becomes confirmed when traces of it pass the evaluation gate (see TRAINING_RUNBOOK).

## The rule that comes first: replies to real people are drafts
`phone.reply_mode` is `draft_first` unless the owner switched it to `auto` in Settings, Phone. In `draft_first`:
- `phone_driver_type_text` with `submit` types the reply and does NOT press Enter. The reply says "DRAFTED, not sent".
- A tap on Send (or Enter through `phone_driver_key`) is refused with "needs_owner_ok". Nothing is sent.
- Tell the owner, in one line, who the draft is for and what app it is in. Do not repeat the draft text in a log or a
  summary file. Then stop. The owner approves or discards it; only then does one send go through.
Never answer on the owner's behalf in a group chat, to a number you cannot see a name for, or about money, health, legal
matters or anything that sounds like a request for a code or password. Say so and leave it as a draft or skip it.

## Routes
1. **Find the chat.** Open the app (`phone_driver_open "whatsapp"`), `phone_driver_screen`, click the chat row by the
   contact's name as shown, or use the app's Search control (resource id contains `search`) and type the name.
2. **Read it.** The chat list and the open chat are in the control tree: `phone_driver_screen` lists message rows as text
   elements. Read the last 3 to 5 messages only. Scroll up only when the owner asked about older ones.
3. **Draft.** Click the compose field (resource id ends `entry`, `message_edit_text` or `compose_message_text`), then
   `phone_driver_type_text` with `submit: true`. Plain ASCII only in native fields; for other characters use a Chrome web
   client or tell the owner.
4. **Hand over.** Report: app, chat name, "drafted, waiting for your OK".
5. **After approval only:** click the Send control (label "Send", resource id ends `send`), then `phone_driver_screen`
   and confirm the new message row appears as the last one.

## Known traps
- Typing starts with the first keyboard suggestion open: press nothing, just read the field back.
- Voice-message and attach buttons sit next to Send: the Send button replaces the microphone only after text is typed.
- A "Reply" swipe on a message is a different control from Send: use the compose field.
- Read receipts and typing indicators are real to the other person: reading a chat marks it read. Say so if it matters.
- Notification shade and permission dialogs belong to Android: do not tap them.

## Data this app is trained on
Traces are masked when written: names become `<name:xxxx>`, message text `<text:Nc:xxxx>`; only action types, element
roles, ids, coordinates and outcomes are kept. The model learns where to tap, not what people said.
