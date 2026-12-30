import sys

from agentic_hans.tools.bring import available, get_shopping_list

if not available():
    sys.exit("BRING_EMAIL und BRING_PASSWORD in der .env setzen.")
print(get_shopping_list(sys.argv[1] if len(sys.argv) > 1 else None))
