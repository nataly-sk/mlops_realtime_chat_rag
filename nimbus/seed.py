import asyncio
import sys
from .client import main

if __name__ == "__main__":
    sys.argv.insert(1, "seed")
    asyncio.run(main())
