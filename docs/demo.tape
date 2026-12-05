# The README demo. Render with `make demo-gif` (needs VHS: brew install vhs).

Output docs/demo.gif
Output docs/demo.mp4

# oncer.dev's design tokens (dark mode). The accent (green) marks the prompt,
# COMMITTED and the one-record line; red the duplicates; amber the timeouts.
Set MarginFill "docs/assets/gif-bg.png"
Set Theme { "name": "Oncer", "background": "#171717", "foreground": "#A3A3A3", "cursor": "#EDEDED", "selection": "#232323", "black": "#171717", "red": "#F87171", "green": "#34D399", "yellow": "#F5B454", "blue": "#8DB4FF", "magenta": "#C4A8FF", "cyan": "#8DB4FF", "white": "#EDEDED", "brightBlack": "#8F8F8F", "brightRed": "#F87171", "brightGreen": "#34D399", "brightYellow": "#F5B454", "brightBlue": "#8DB4FF", "brightMagenta": "#C4A8FF", "brightCyan": "#8DB4FF", "brightWhite": "#EDEDED" }

Set Shell "bash"
Set FontFamily "Geist Mono"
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
