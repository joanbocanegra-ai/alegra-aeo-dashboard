"""Coarse collection progress and safe console+file output, no API calls."""
from __future__ import annotations

class ProgressReporter:
    def __init__(self,country,total,*,emit=None):
        if total<=0:raise ValueError('Expected a positive replica total')
        self.country=country
        self.total=total
        self.emit=emit or (lambda line:print(line,flush=True))
        self.last_bucket=-1
    def update(self,valid):
        if not 0<=valid<=self.total:raise ValueError('Invalid completed count')
        bucket=(valid*20)//self.total
        if bucket<=self.last_bucket:return
        self.last_bucket=bucket
        percent=valid*100/self.total
        suffix=' | recolección completa; no implica publicación' if valid==self.total else ''
        self.emit(f'{self.country} | {valid}/{self.total} réplicas válidas | {percent:.1f}%{suffix}')

class DualOutput:
    """Write the same text to console and log; output errors never stop work."""
    def __init__(self,console,log):
        self.console=console
        self.log=log
    def write(self,text):
        for target in (self.console,self.log):
            try:target.write(text)
            except OSError:pass
        return len(text)
    def flush(self):
        for target in (self.console,self.log):
            try:target.flush()
            except OSError:pass
    def isatty(self):
        return bool(getattr(self.console,'isatty',lambda:False)())
    @property
    def encoding(self):
        return getattr(self.console,'encoding','utf-8')
