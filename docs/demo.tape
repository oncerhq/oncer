# The README demo. Render with `make demo-gif` (needs VHS: brew install vhs).

Output docs/demo.gif
Output docs/demo.mp4

# Colours, from the oncer.dev demo panel. MarginFill is the site's background; the
# accent (green) marks COMMITTED and the one-record line, red the duplicates,
# yellow the timeouts.
Set MarginFill "#0A0A0A"
Set Theme { "name": "Oncer", "background": "#111111", "foreground": "#EDEDED", "cursor": "#EDEDED", "selection": "#2A2A2A", "black": "#1A1A1A", "red": "#F87171", "green": "#6EE7B7", "yellow": "#FBBF24", "blue": "#93C5FD", "magenta": "#C4B5FD", "cyan": "#7CC4F5", "white": "#EDEDED", "brightBlack": "#6B6B6B", "brightRed": "#F87171", "brightGreen": "#6EE7B7", "brightYellow": "#FBBF24", "brightBlue": "#93C5FD", "brightMagenta": "#C4B5FD", "brightCyan": "#7CC4F5", "brightWhite": "#FFFFFF" }

Set Shell "bash"
Set FontSize 20
Set Width 1200
Set Height 680
Set Padding 24
Set Margin 40
Set WindowBar Colorful
Set BorderRadius 10
Set TypingSpeed 35ms

Hide
Type "source .venv/bin/activate && export PS1='$ ' && clear"
Enter
Sleep 500ms
Show

Type "oncer demo --naive"
Sleep 300ms
Enter
Sleep 3.5s

Hide
Type "clear"
Enter
Show
Type "oncer demo --check-then-retry"
Sleep 300ms
Enter
Sleep 4s

Hide
Type "clear"
Enter
Show
Type "oncer demo"
Sleep 300ms
Enter
Sleep 5.5s

Hide
Type "clear"
Enter
Show
Type "oncer timeline last --demo"
Sleep 300ms
Enter
Sleep 6s
