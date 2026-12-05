# The README demo. Render with `make demo-gif` (needs VHS: brew install vhs).

Output docs/demo.gif
Output docs/demo.mp4

# A soft terminal look. The accent (green) marks the prompt, COMMITTED and the
# one-record line; red the duplicates; yellow the timeouts.
Set MarginFill "docs/assets/gif-bg.png"
Set Theme { "name": "Oncer", "background": "#1E2127", "foreground": "#ABB2BF", "cursor": "#E6E6E6", "selection": "#3E4451", "black": "#1E2127", "red": "#F28B82", "green": "#6EE7B7", "yellow": "#F2C97D", "blue": "#8AB4F8", "magenta": "#C4B5FD", "cyan": "#8AB4F8", "white": "#E6E6E6", "brightBlack": "#5C6370", "brightRed": "#F28B82", "brightGreen": "#6EE7B7", "brightYellow": "#F2C97D", "brightBlue": "#8AB4F8", "brightMagenta": "#C4B5FD", "brightCyan": "#8AB4F8", "brightWhite": "#E6E6E6" }

Set Shell "bash"
Set FontFamily "JetBrains Mono, Fira Code, monospace"
Set FontSize 20
Set LineHeight 1.4
Set Width 1200
Set Height 980
Set Padding 32
Set Margin 48
Set WindowBar Colorful
Set BorderRadius 14
Set TypingSpeed 35ms

Hide
Type `source .venv/bin/activate; PS1='\[\e[32m\]$\[\e[97m\] '; trap 'printf "\e[0m"' DEBUG; clear`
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
