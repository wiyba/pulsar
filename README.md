# pulsar

`STATE_DIRECTORY` used to specify directory for `state.json` with sessions, toggles and credentials, using current by default

`LINKS` used to specify SSE-source of links, using `http://127.0.0.1:8891/links` by default, only `https://pulse.mirea.ru/lessons/visiting-logs/selfapprove?token=<uuid>` is accepted

`users` in config is a whitespace separated list of telegram ids allowed to use the bot, the first one is the admin, `imap` gives an id a mailbox to read the code from the mail from instead of asking for it

the admin gets unexpected errors of everyone (once an hour for each kind) and a run of all reports on its own session after every new build of pulse, checked every 30 minutes

`/setup <chat> [thread]` sent to the bot by the admin creates a message with the latest link in that chat (thread for forum groups), pins it and saves its ids to `state.json` to keep it updated

`логин` asks for university mail and password once and keeps them in `state.json`, later logins ask only for the code from the mail

sessions are renewed through sso without login while sso allows it, after that every command answers `обновите сессию` (users with marks enabled get that as a reminder between 8 and 22)

### startup

```
pulsar config.json
```

### config example
```json
{
  "token": "telegram bot token",
  "users": "1 2",
  "imap": {
    "1": { "host": "mail.example.org", "user": "me@example.org", "password": "abcdefgh", "folders": ["INBOX"] }
  }
}
```
