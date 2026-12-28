# Terminal ASCII

Runs a terminal command and plays its output as a live ASCII animation on the desktop.

It is made for full-screen terminal animations such as `cmatrix`, `lavat` and `sl`. The
command runs in a real pseudo terminal (TERM=xterm-256color) of the size chosen in the widget
settings, and its screen is drawn with monospace characters in the shell theme's colours.

## Requirements

- Serpantinum 2.8.1 or newer.
- `python3` (standard library only).
- The program you put in the command, for example `cmatrix`, `lavat` or `sl`.

## Install

From the marketplace, or from the command line:

```sh
serpantinum plugin install Bjork133/terminal-ascii
```

## Use

1. Right click the desktop, open the widget editor and add **Terminal ASCII** under
   **Plugins**.
2. Select the widget and type a command in **Command**, for example `sl`, `cmatrix` or
   `lavat -c blue`.
3. Press **Done**. Click the widget to restart a command that stopped with an error.

Each widget has its own command and grid size:

| Setting | What it does |
| --- | --- |
| Command | A shell command, e.g. `lavat -c red`. It runs through `/bin/sh -c`. |
| Columns | Terminal width: 40, 60, 80, 100, 120 or 160 characters. |
| Rows | Terminal height: 12, 18, 24, 30, 36 or 48 characters. |

The characters scale to fit the widget. Changing the grid restarts the command.

## Behaviour

- A command that exits after animating (like `sl`) is started again after a short pause.
- A one-shot fetch command (`fastfetch`, `neofetch`, `pfetch` and any command whose name
  ends in `fetch`, plus `macchina`) is shown once and stays on screen.
- Any other command that exits without ever changing the screen (like `ls` or `echo hi`),
  fails, or cannot be found is stopped and shown as an error. Click the widget to run it
  again.
- Commands that keep running and animating (like `cmatrix` or `lavat`) run until the widget
  is hidden, removed or the shell restarts.
- While the widget is hidden, being edited or drawn as a small preview, it does not run.
- The terminal parser supports cursor movement, clearing, scrolling, the alternate screen,
  insert/delete, bold/italic/underline/reverse/strike and 16/256/true colours. The basic 16
  ANSI colours follow the theme; 256 and true colours are drawn as they are.

## What it does on your computer

- It asks for the `exec` permission to run `python3` with `term_ascii.py`. The script opens
  a pseudo terminal and runs the command you typed through `/bin/sh -c`.
- It starts one script process for each visible widget. The process and its command end
  when the widget hides, is removed or the shell restarts.
- It does not use the internet and writes no files.

## Terminal use

The driver also works without the shell:

```sh
python3 term_ascii.py 80 24 "lavat -c red"
```

It prints one JSON line per screen change. See the docstring at the top of `term_ascii.py`.

## Tests

```sh
python3 -I test_term_ascii.py
```
