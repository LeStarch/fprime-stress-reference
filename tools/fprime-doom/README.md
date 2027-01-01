# fprime-doom

One-shot launcher for running the fprime-stress-reference deployment
under YAMCS with the DOOM web display:

```sh
fprime-doom               # DOOM (default)
fprime-doom --game chex   # Chex Quest
```

It wraps [`fprime-yamcs`](https://github.com/fprime-community/fprime-yamcs)
and, from the project checkout, automatically:

- resolves the built deployment binary and JSON dictionary under
  `build-artifacts/`,
- fetches the shareware DOOM WAD with `fprime-get-doom` if it is missing,
- selects the game the flight software runs (`--game doom|chex`, passed
  to the binary as `FPRIME_STRESS_GAME`); Chex Quest needs `chex.wad` in the
  deployment's `data/` directory (`fprime-get-doom --game chex`), is
  never fetched implicitly, and is never replaced by DOOM when missing,
- loads the `doom-display` yamcs-web extension from
  `lib/fprime-stress/yamcs-plugin/`,
- marks the `DoomSubtopology.frameTlmProcessor.FrameRow*` / `PaletteOut` channels
  realtime-only so the ~2.4 MB/s frame stream is never archived,
- launches the flight software alongside YAMCS.

Open http://localhost:8090, click the floating **DOOM** button, press
**Start**, and click the canvas to play. The panel also offers
**Reset** (back to the boot title screen) and **Record/Stop
Recording** (download sent commands as an F Prime `.seq` file).
Requires a JDK on the PATH (fprime-yamcs requirement; the pinned wheel
ships the prebuilt plugin jar, so Maven is not needed).

Stopping: `Ctrl-C`, `Ctrl-\`, closing the terminal, or SIGTERM, SIGHUP
or SIGQUIT sent to `fprime-doom`, stops everything it started
(`fprime-yamcs`, YAMCS, the flight software and the helper processes)
and frees the ports. It first asks for an orderly
shutdown, and kills what is still running after 15 seconds, or at once
on a second signal. The exit code is 128 plus the signal number. If
`fprime-yamcs` exits by itself, `fprime-doom` stops the rest and exits
with its code. It only ever signals processes it started. A signal that
was ignored when `fprime-doom` started stays ignored, so
`nohup fprime-doom` survives SIGHUP.

`fprime-doom` cannot act on SIGKILL: `kill -9` of the launcher leaves
`fprime-yamcs`, YAMCS, the flight software and the helpers running, the
ports taken, and a temporary `.yml` in the temporary directory. Clean up
by stopping the group they run in; its id is the PID of `fprime-yamcs`:

```bash
pgrep -o -f fprime-yamcs           # the oldest match is fprime-yamcs itself
kill -INT -- -<that PID>           # the whole group; -KILL if it stays
```

Options: `--game doom|chex` selects the game (default DOOM; Chex Quest
is General Mills' property, so you must have the right to use the files
you supply; to change game, stop `fprime-doom` and start it again);
`--no-app` skips launching the flight software (attach your
own); `--project-root DIR` overrides checkout auto-detection; all
other arguments are forwarded to `fprime-yamcs`.
