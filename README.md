hi!
this is a simple python script i made because i was frustrated with FDM.
its a very simple and lightweight script that currently only works on Windows with F---Fast links.

how to use it:

1. grab the batch_downloader.py file and the python interpreter for windows
2. run:
```powershell
pip install curl_cffi
```
3. grab a set of links from the F---Fast filehoster and put them into a links.txt inside
   the same folder as the python script
4. run the script using:
```powershell
python batch_downloader.py -w 8
```
5. wait for the downloads to finish!

currently, it only works on Windows right now, and only on F---Fast filehosters.
linux/macOS support will be added soon, alongside with other filehosters! OwO

# Update Note

### Added

#### Interactive launch mode

- Running the script with no arguments (`python batch_downloader.py`, or double-clicking it) now opens an interactive menu instead of silently using defaults.
- Previously you had to remember and type flags like `-w 8` every time. The menu removes that step.

#### Startup settings screen

- On launch, all current settings are printed in a table: input file, download folder, workers, retries, timeout, overwrite, referer and cookie.
- Paths are shown in full, so you can see exactly where files will be saved.
- Press Enter to start, type `set` to edit settings, or type `q` to quit.

#### Session-only `set` command

- Typing `set` walks through every setting one at a time. Pressing Enter on a prompt keeps the current value, so you only change what you want & they're apply until the script closes. Nothing is written to disk, and defaults return on the next launch.
- Retries and timeout must be whole numbers of 1 or more. Overwrite accepts `y/yes/true/1` or `n/no/false/0`.
- Referer and Cookie, typing `-` clears the value. Enter keeps it.

#### Multi-line live progress dashboard

- Overall Line : files finished out of total, total data downloaded, combined speed, and elapsed time.
- File Line : filename, progress bar, percentage, downloaded/total size, speed, and ETA.
- ANSI handling is switched on for Windows 10+ consoles using the standard `os.system("")` trick. No library is needed.

#### Ctrl+C handling

- Pressing Ctrl+C now stops cleanly. The dashboard is cleared, running `curl` processes are terminated, queued downloads are cancelled, and the script exits.
- `.part` files are kept, and `curl -C -` resumes them on the next run.

### Changes to the program

- The script called `curl.exe` unconditionally, which only exists on Windows. It now uses `curl.exe` on Windows and `curl` everywhere else (constant `CURL`).
- Previously a cancelled download could be retried automatically. The `stopping` flag prevents that.
