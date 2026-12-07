import sys

from agentic_hans.tools.costs import get_costs

print(get_costs(sys.argv[1] if len(sys.argv) > 1 else "monat"))
