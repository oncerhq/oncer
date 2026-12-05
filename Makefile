.PHONY: demo-gif docs docs-serve

# Re-render docs/demo.gif and docs/demo.mp4 (needs VHS: brew install vhs).
demo-gif:
	uv sync --all-extras
	vhs docs/demo.tape
	@ls -lh docs/demo.gif docs/demo.mp4

docs:
	uv run --group docs mkdocs build --strict

docs-serve:
	uv run --group docs mkdocs serve
