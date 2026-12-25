# tmux-guard

Brings Claude Code and Codex sessions in tmux back after a crash or reboot, and emails you about it.
Made for macOS, for people who run several agents in tmux and talk to them from a phone.

After a reboot, once the disk is unlocked:

1. You get an email: the machine is back, and these sessions were open.
2. The tmux windows that held Claude or Codex sessions are rebuilt, and the sessions are resumed with
   remote control on.
3. A second email lists which sessions started and which did not.

Windows without a session (plain shells, dev servers, scripts) are named in the email but not restored.

## Install

Needs macOS, tmux, the `claude` and/or `codex` CLI, and Remote Login (ssh) switched on for automatic
recovery. No admin rights and no Python packages.

Create `~/.config/tmux-guard/config.json`:

```json
{
  "to": "you@example.org",
  "smtp_host": "smtp.example.org",
  "smtp_port": 25
}
```

Then:

```sh
python3 tmux_guard.py install      # copies itself to ~/.local/bin/tmux-guard, adds a cron job
tmux-guard test-mail               # check that it arrives, and is not in spam
tmux-guard enable-auto             # optional: recover without you after a reboot
tmux-guard status
```

Run `install` again after editing `tmux_guard.py`; cron uses the installed copy.

| Config key | Meaning |
|---|---|
| `to`, `smtp_host` | required |
| `from`, `smtp_port` | default: same as `to`, 25 |
| `smtp_user`, `smtp_password_file` | login, only sent if the server offers STARTTLS |
| `auto_recover` | `false` turns automatic recovery off |

## Use

```sh
tmux-guard recover              # show the plan, ask, restore
tmux-guard recover --dry-run    # only show the commands
tmux-guard list                 # saved snapshots; restore one with recover --snapshot KEY
tmux-guard uninstall            # stop the guard, see below
```

After a crash, run `recover` before opening Codex yourself. All Codex windows share one background
service, and turning remote control on later restarts it.

Day to day there is nothing to do: opened and closed sessions are picked up at the next check. Before a
planned reboot, close sessions you do not want back more than 10 minutes ahead; anything closed later is
treated as part of a crash and restored.

## Stop and restart

Stop everything. Running sessions are not affected; settings and snapshots stay on disk:

```sh
tmux-guard uninstall            # removes the cron job and the recovery key's access
```

Start again, from the folder with this repository:

```sh
rm -rf ~/.local/state/tmux-guard
python3 tmux_guard.py install
tmux-guard enable-auto
```

The first line clears old snapshots. Without it, a reboot that happened while the guard was off is taken
for a new crash, and old sessions are reopened.

Stop only automatic recovery and keep the emails: set `"auto_recover": false` in the config file.
`tmux-guard recover` still works by hand.

Remove it for good:

```sh
tmux-guard uninstall
rm -rf ~/.local/bin/tmux-guard ~/.config/tmux-guard ~/.local/state/tmux-guard
```

## How it works

- Cron runs `tmux-guard tick` every minute. It saves a snapshot of tmux and compares the boot ID and tmux
  server with the previous minute. Cron is used because LaunchAgents may not start until the user logs in.
- Claude sessions are identified through `~/.claude/sessions`, Codex threads through the pane title and
  Codex's local database, which is only read.
- macOS denies cron access to `~/Desktop` and similar folders, so automatic recovery connects to the same
  machine over ssh. `enable-auto` creates a key for this that is accepted only from the machine itself and
  can run nothing but `tmux-guard auto-recover`.
- Each snapshot is restored once, and a session that is already running is not started again.

Snapshots and state are in `~/.local/state/tmux-guard`, readable only by you. Emails contain session names
and folders, but no command lines. They are unencrypted if the mail server does not offer STARTTLS.

## Limits

- With FileVault on, nothing runs after a reboot until someone unlocks the disk, so no email is sent either.
- Every reboot is reported: telling a crash from a planned restart needs admin rights.
- If tmux disappears without a reboot you get an email, but recovery is not automatic, since you may have
  closed it yourself.
- If sessions die while tmux keeps running, there is no email.
- The Claude and Codex files it reads are internal to those tools and may change with an update.

## Tests

```sh
/usr/bin/python3 -m unittest -v
```

They use temporary folders and do not touch real sessions, mail or cron.
