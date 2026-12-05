.PHONY: demo-gif docs docs-serve

# Re-render docs/demo.gif and docs/demo.mp4 (needs VHS: brew install vhs, ffmpeg,
# and the JetBrains Mono font: brew install --cask font-jetbrains-mono).
demo-gif:
	uv sync --all-extras
	docs/gif-background.sh $$(sed -n 's/^Set Width //p' docs/demo.tape) $$(sed -n 's/^Set Height //p' docs/demo.tape)
	vhs docs/demo.tape
	@ls -lh docs/demo.gif docs/demo.mp4

docs:
	NO_MKDOCS_2_WARNING=1 uv run --group docs mkdocs build --strict

docs-serve:
	NO_MKDOCS_2_WARNING=1 uv run --group docs mkdocs serve
