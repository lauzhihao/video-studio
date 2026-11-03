"""
Video Studio shared CLI, production manifest and channel-specific workflows.

Current source map and operating rules: AGENT-ENTRY.md. Duration and format
constraints live in studio.editorial; pipeline assembles existing assets through
studio.pipeline. Generation uses the selected account's verified capabilities.
Video assets pass super-resolution before stitching; image projects animate
frames before mastering and subtitles. Publication records metadata, then purges
project audio/video through studio.cleanup.

Donut account automation uses background DOM/Page/Input operations and never
activates the user's window. Self-owned headless renderers have a separate scope.
"""

__version__ = "2.0.0"
