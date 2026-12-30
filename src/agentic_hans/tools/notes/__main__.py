import sys

from agentic_hans.tools.notes import search_notes

print(search_notes(" ".join(sys.argv[1:]) or None))
