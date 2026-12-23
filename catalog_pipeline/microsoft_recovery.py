"""Bound transient retries and isolate unavailable public sources for one job."""
from collections import Counter
from http.client import HTTPException
import subprocess
import time
from urllib.error import HTTPError
from xml.etree.ElementTree import ParseError


class Recovery:
    def __init__(self):
        self.failures = Counter()
        self.stopped = set()
        self.consecutive = Counter()

    def get(self, source, read):
        if source in self.stopped:
            self.failures[source + '/deferred'] += 1
            return None
        for delay in (0, 3, 12):
            if delay:
                time.sleep(delay)
            try:
                result = read()
            except HTTPError as exc:
                exc.close()
                reason = str(exc.code)
                if exc.code in (401,403,429,503):
                    self.stopped.add(source)
                    break
                if exc.code not in (408,500,502,504):
                    break
            except (ParseError, HTTPException, EOFError, OSError) as exc:
                reason = type(exc).__name__
            except (ValueError, KeyError, TypeError, AttributeError, subprocess.SubprocessError) as exc:
                reason = type(exc).__name__
                break
            else:
                self.consecutive[source] = 0
                return result
        self.failures[source + '/' + reason] += 1
        self.consecutive[source] += 1
        if self.consecutive[source] >= 3:
            self.stopped.add(source)
        return None
