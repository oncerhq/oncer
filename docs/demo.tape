# The README demo. Render with `make demo-gif` (needs VHS: brew install vhs).

Output docs/demo.gif
Output docs/demo.mp4

# Brand colours: change them here only. MarginFill is the frame; the theme's green
# (the accent) colours COMMITTED in the demo's output. Each appears once.
Set MarginFill "#0F2A21"
Set Theme { "name": "Oncer", "background": "#0B1612", "foreground": "#E6EDEA", "cursor": "#E6EDEA", "selection": "#1F3A30", "black": "#0B1612", "red": "#F87171", "green": "#6EE7B7", "yellow": "#FCD34D", "blue": "#93C5FD", "magenta": "#C4B5FD", "cyan": "#67E8F9", "white": "#E6EDEA", "brightBlack": "#5B6B65", "brightRed": "#FCA5A5", "brightGreen": "#A7F3D0", "brightYellow": "#FDE68A", "brightBlue": "#BFDBFE", "brightMagenta": "#DDD6FE", "brightCyan": "#A5F3FC", "brightWhite": "#FFFFFF" }

Set Shell "bash"
Set FontSize 20
Set Width 1200
Set Height 720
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
