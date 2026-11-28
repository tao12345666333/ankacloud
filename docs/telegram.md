# Telegram

The same control plane from your phone. Messages go to the **current thread** — which works in its
own sandbox — and when there is no current thread the home agent answers directly or dispatches new
work. Thread output, scheduled-task results and completion summaries all arrive in chat.

## Channel

### Configure it

**Settings → Telegram**: the bot token (BotFather → `/newbot`) and the user ids allowed to use the
bot (ask [@userinfobot](https://t.me/userinfobot); comma-separated). Saving reloads the channel in
place — only a token change restarts the bot, and editing the allowlist does not interrupt a running
turn. **Check token** calls `getMe` to verify.

Environment variables (`TELEGRAM_BOT_TOKEN`, `TELEGRAM_ALLOWED_USER_IDS`) still work for automated
first-time installs; a value saved in the UI wins.

With neither configured the channel does not start and the Web UI works as usual. Security is
fail-closed: only allowlisted users are served, everyone else is silently ignored, and an empty
allowlist serves nobody.

### Commands

| Command | What it does |
| --- | --- |
| `/new [title]` | Create a thread and make it current |
| `/threads` | List recent threads |
| `/switch <id or prefix>` | Switch the current thread |
| `/home [text]` | Leave the current thread and go back to the home agent; with text, asks it once |
| `/status` | Sandbox/agent state of the current thread and the running turn (or the last reply) |
| `/cancel` | Cancel the current turn (no current thread: cancels the home agent's) |
| `/archive` | Archive the current thread (kill the sandbox, consolidate memory) and go home |
| `/clear` (or `/reset`) | Start a new home session; long-term memory is kept |
| `/help` | List the commands |

Plain text with a current thread goes to that thread (streamed into one message, finalized when the
turn ends); without one it goes to the home agent, which either answers itself or dispatches with
`create_thread` — a dispatched thread becomes the current one automatically.

## Completion notifications

Tick **"Notify me on Telegram when a turn finishes"** when creating a thread: every turn that ends
(completed, failed or cancelled) pushes one message with the status, title and thread id, plus one
line of error text when it failed.

```
✅ Thread finished
Fix login redirect loop
t-1a2b3c4d5e6f · ankacloud
```

Intermediate state — tool calls, progress, streamed output — is never pushed. A tool that fails
inside a turn is just a tool result the agent works around; the turn still completes.

The push uses **its own bot**, not the channel's: the channel long-polls its token, and a slow push
sharing that process would compete with chat replies. The notify bot only calls `sendMessage` from a
background task, so a failed push is logged and never delays a turn.

Configure it in **Settings → Notifications**:

- **Bot token** — can be a different bot from the channel's.
- **Chat ids** — comma-separated recipients. Your own Telegram user id, or a negative id for a
  group. Send the bot a message once first, otherwise Telegram refuses to deliver.

Environment equivalents: `NOTIFY_TELEGRAM_BOT_TOKEN`, `NOTIFY_TELEGRAM_CHAT_IDS` (and
`NOTIFY_TELEGRAM_API_BASE` for a self-hosted Bot API server). The checkbox is shown even when
nothing is configured, but creating such a thread is refused with a pointer to the settings page.
From Telegram, the home agent can set the same flag with `create_thread(notify_on_complete=true)`.