import codecs
import sys
from contextlib import contextmanager
import subprocess
import base64
import shutil
import hashlib
import pickle
import io
from pathlib import Path
APP_DIR = Path(sys.executable if getattr(sys, "frozen", False) else __file__).resolve().parent
DATA_DIR = APP_DIR / "replay-data"
CACHE_DIR = DATA_DIR / "checkpoints"
from importlib.metadata import version
import json
import copy
import tkinter.font as tkfont
import time
import os
import re
import threading
import queue
import zlib
import tempfile
import bisect
import mmap
from collections import Counter
import tkinter as tk
from tkinter import ttk, filedialog, messagebox, simpledialog
# Byte-oriented search avoids emulating or loading the entire raw log into RAM.
# Strip ESC-based controls, retaining CR/LF/TAB. This is not a terminal emulator.
SEARCH_CONTROL = re.compile(rb'\x1b(?:\[[0-?]*[ -/]*[@-~]|[\]P^_X]|[ -/]*[0-~])?|[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]')
SEARCH_STRING_END = re.compile(rb'\x1b\\|[\x07\x18\x1a]')
SEARCH_CHUNK = 1024*1024


def search_text_runs(data,start=0,limit=None):
    """Yield retained raw byte ranges; start must be outside an escape sequence."""
    size=len(data); limit=size if limit is None else min(size,limit)
    pos=start
    while pos<limit:
        hit=SEARCH_CONTROL.search(data,pos,limit)
        if hit is None:
            yield pos,limit; break
        a,b=hit.span()
        if a>pos:yield pos,a
        # A clipped CSI at the requested limit does not affect the count of
        # retained bytes before that limit. Parse the full token when needed.
        if data[a:a+1]==b'\x1b':
            if limit<size:
                token=SEARCH_CONTROL.match(data,a)
                b=token.end()
            if data[a:a+2] in (b'\x1b]',b'\x1bP',b'\x1b^',b'\x1b_',b'\x1bX'):
                end=SEARCH_STRING_END.search(data,a+2)
                b=end.end() if end is not None else size
        pos=b


class SearchMap:
    """Sparse raw/clean offsets at safe boundaries, not one entry per escape."""
    def __init__(self,points=None):
        self.points=points if points is not None else [(0,0)]
        self.raw=[p[0] for p in self.points]; self.clean=[p[1] for p in self.points]
    def to_clean(self,data,offset):
        offset=max(0,min(len(data),offset)); i=bisect.bisect_right(self.raw,offset)-1
        return self.clean[i]+sum(b-a for a,b in search_text_runs(data,self.raw[i],offset))
    def to_raw(self,data,offset,end=False):
        offset=max(0,min(self.clean[-1],offset))
        if end and offset>0:
            i=bisect.bisect_left(self.clean,offset)-1
        else:
            i=bisect.bisect_right(self.clean,offset)-1
        i=max(0,i); count=self.clean[i]
        limit=self.raw[i+1] if i+1<len(self.raw) else len(data)
        for a,b in search_text_runs(data,self.raw[i],limit):
            n=b-a
            if end and count<offset<=count+n:return a+offset-count
            if not end and count<=offset<count+n:return a+offset-count
            count+=n
        return len(data)


def strip_search_stream(data,out,progress):
    points=[(0,0)]; clean=0; last=0
    for a,b in search_text_runs(data):
        # Bound both the copy allocation and the size of the offset index.
        if a-last>=SEARCH_CHUNK:
            points.append((a,clean)); last=a; progress(a)
        for i in range(a,b,SEARCH_CHUNK):
            j=min(i+SEARCH_CHUNK,b); out.write(data[i:j]); clean+=j-i
            if j-last>=SEARCH_CHUNK:
                points.append((j,clean)); last=j; progress(j)
    if points[-1]!=(len(data),clean):points.append((len(data),clean))
    progress(len(data)); out.flush()
    return SearchMap(points)


def compile_search(term,regex,case_sensitive,encoding=None):
    if encoding is not None:
        # PuTTY's ESC controls are ASCII bytes. Do not silently misinterpret
        # encodings such as UTF-16 in byte mode.
        if codecs.lookup(encoding).name=='utf-8-sig':encoding='utf-8'
        if '\x1b[A'.encode(encoding)!=b'\x1b[A':
            raise ValueError('Fast search requires an ASCII-compatible encoding. Use screen search.')
        term=term.encode(encoding)
    return re.compile(term if regex else re.escape(term),0 if case_sensitive else re.IGNORECASE)


def literal_search(data,needle,boundary,direction,case_sensitive,progress):
    """Bounded allocations, real progress and correct chunk overlap."""
    size=len(data); boundary=max(0,min(size,boundary)); n=len(needle)
    if not n:return None
    if not case_sensitive:needle=needle.lower()
    def find(lo,hi,reverse=False):
        if case_sensitive:return data.rfind(needle,lo,hi) if reverse else data.find(needle,lo,hi)
        chunk=data[lo:hi].lower(); i=chunk.rfind(needle) if reverse else chunk.find(needle)
        return -1 if i<0 else lo+i
    if direction>0:
        for lo in range(boundary,size,SEARCH_CHUNK):
            hi=min(size,lo+SEARCH_CHUNK+n-1); i=find(lo,hi)
            if i>=0:progress(i+n); return i,i+n
            progress(min(size,lo+SEARCH_CHUNK))
        progress(size); return None
    last=boundary-n
    while last>=0:
        lo=max(0,last-SEARCH_CHUNK+1); i=find(lo,last+n,True)
        if i>=0:progress(i); return i,i+n
        progress(lo); last=lo-1
    progress(0); return None


def scan_search(data,pattern,boundary,direction,progress,literal=None,case_sensitive=True):
    size=len(data); boundary=max(0,min(size,boundary))
    if literal is not None:return literal_search(data,literal,boundary,direction,case_sensitive,progress)
    # Arbitrary regexes may span the entire log. Use the complete mapping,
    # not fixed windows. Python re cannot expose intermediate scan offsets.
    if direction>0:
        match=pattern.search(data,boundary); progress(match.end() if match else size)
        return match.span() if match else None
    last=None; report=0
    for match in pattern.finditer(data):
        if match.start()>=boundary or match.end()>boundary:break
        last=match.span()
        if match.end()-report>=SEARCH_CHUNK:progress(match.end()); report=match.end()
    progress(boundary)
    return last


def fast_search_worker(args):
    folder=Path(args['folder']); last_report=0
    def publish(payload):
        temp=folder/'status.tmp'; temp.write_text(json.dumps(payload),encoding='utf-8')
        for attempt in range(10):
            try:os.replace(temp,folder/'status.json'); break
            except PermissionError:
                if attempt==9:raise
                time.sleep(.01)
    def progress(phase,offset):
        nonlocal last_report
        now=time.monotonic()
        if now-last_report>=.15:
            publish({'phase':phase,'offset':offset}); last_report=now
    try:
        path=args['path']; st=os.stat(path)
        if [st.st_size,st.st_mtime_ns]!=args['signature']:raise ValueError('Log changed before search')
        encoding=args['encoding']
        if codecs.lookup(encoding).name=='utf-8-sig':encoding='utf-8'
        pattern=compile_search(args['term'],args['regex'],args['case'],encoding)
        literal=None if args['regex'] else args['term'].encode(encoding)
        boundary=args['boundary']; direction=args['direction']; mode=args['mode']; span=None
        # Backward regex finds the last non-overlapping match in the prefix;
        # literal backward search starts at the boundary and moves left.
        prefix=args['regex'] and direction<0
        initial=0 if prefix else boundary
        with open(path,'rb') as f:
            if st.st_size:
                with mmap.mmap(f.fileno(),0,access=mmap.ACCESS_READ) as data:
                    if mode=='raw':
                        publish({'phase':'scan','offset':initial})
                        span=scan_search(data,pattern,boundary,direction,lambda x:progress('scan',x),literal,args['case'])
                    else:
                        # Reuse the cleaned stream only while this log is open.
                        # Publish the small sparse index last, so cancellation
                        # during stripping never leaves a usable partial index.
                        plain=Path(args['plain_folder']); clean_file=plain/'plain.bin'; index_file=plain/'plain.json'
                        mapping=None
                        try:
                            meta=json.loads(index_file.read_text(encoding='utf-8'))
                            if meta['signature']==args['signature'] and meta['path']==path and clean_file.stat().st_size==meta['points'][-1][1]:
                                mapping=SearchMap(meta['points'])
                        except (OSError,ValueError,KeyError,IndexError,TypeError):pass
                        if mapping is None:
                            publish({'phase':'strip','offset':0})
                            index_file.unlink(missing_ok=True)
                            with open(clean_file,'wb') as out:mapping=strip_search_stream(data,out,lambda x:progress('strip',x))
                            st2=os.stat(path)
                            if [st2.st_size,st2.st_mtime_ns]!=args['signature']:raise ValueError('Log changed during stripping')
                            tmp=plain/'index.tmp'; tmp.write_text(json.dumps({'signature':args['signature'],'path':path,'points':mapping.points}),encoding='utf-8'); os.replace(tmp,index_file)
                        clean_boundary=mapping.to_clean(data,boundary)
                        publish({'phase':'scan','offset':initial})
                        def report(x):
                            raw=mapping.to_raw(data,x,end=direction>0 or prefix)
                            progress('scan',max(boundary,raw) if direction>0 else min(boundary,raw))
                        with open(clean_file,'rb') as out:
                            if mapping.clean[-1]:
                                with mmap.mmap(out.fileno(),0,access=mmap.ACCESS_READ) as clean:
                                    span=scan_search(clean,pattern,clean_boundary,direction,report,literal,args['case'])
                            else:span=scan_search(b'',pattern,0,direction,lambda x:None,literal,args['case'])
                        if span is not None:
                            a,b=span; start=mapping.to_raw(data,a); end=mapping.to_raw(data,b,True) if b>a else start; span=(start,max(start,end))
                            if direction>0 and span[0]<boundary or direction<0 and (span[0]>=boundary or span[1]>boundary):span=None
            else:span=scan_search(b'',pattern,0,direction,lambda x:None,literal,args['case'])
        st=os.stat(path)
        if [st.st_size,st.st_mtime_ns]!=args['signature']:raise ValueError('Log changed during search')
        checked=(boundary,span[1] if span else st.st_size) if direction>0 else ((0 if prefix or span is None else span[0]),boundary)
        publish({'done':True,'span':span,'range':checked})
    except Exception as exc:
        publish({'done':True,'error':str(exc)})

# A fast-search child needs neither a GUI nor a terminal emulator.
if __name__=='__main__' and len(sys.argv)>2 and sys.argv[1]=='--search-worker':
    fast_search_worker(json.loads(Path(sys.argv[2]).read_text(encoding='utf-8'))); sys.exit(0)

try:
    import pyte
except ImportError:
    if __name__!='__main__' or (len(sys.argv)>1 and sys.argv[1] in ('--segment-worker','--index-worker')):raise
    root = tk.Tk(); root.withdraw()
    messagebox.showerror('Missing dependency', 'Run: python -m pip install pyte')
    raise SystemExit(1)

# Keep terminal control sequences intact, and split normal text at line breaks.
TOKENS = re.compile(r'\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[P^_].*?\x1b\\|\x1b[ -/]*[@-~]|[^\x1b\r\n\b\t\x07]+|.', re.S)

# Strip terminal queries and string controls that pyte does not fully support.
# Retain partial sequences across input blocks.
def human_size(n):
    if n < 1024: return f'{n} B'
    for unit in ('KiB', 'MiB', 'GiB', 'TiB'):
        n /= 1024
        if n < 1024 or unit == 'TiB': return f'{n:.2f} {unit}'

@contextmanager
def data_lock(path):
    with open(path, 'a+b') as f:
        if os.name == 'nt':
            import msvcrt
            if f.tell() == 0: f.write(b'0'); f.flush()
            f.seek(0); msvcrt.locking(f.fileno(), msvcrt.LK_LOCK, 1)
            try: yield
            finally: f.seek(0); msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(f, fcntl.LOCK_EX)
            try: yield
            finally: fcntl.flock(f, fcntl.LOCK_UN)

def merge_settings(disk, local, active):
    result = dict(disk)
    result.update({k:v for k,v in local.items() if k not in ('files','recent')})
    records = dict(disk.get('files', {}))
    if active and active in local.get('files', {}): records[active] = local['files'][active]
    result['files'] = records
    recent = ([active] if active else []) + disk.get('recent', [])
    result['recent'] = list(dict.fromkeys(recent))[:15]
    return result

class Filter:
    # Streaming control-string filter. Never retain arbitrary malformed input.
    def __init__(self):
        self.state = 'text'
        self.pending = ''
    def feed(self, text, final=False):
        out = []
        i=0
        while i<len(text):
            if self.state == 'text':
                stop=text.find('\x1b',i)
                if stop<0:
                    out.append(text[i:]); break
                if stop>i:out.append(text[i:stop])
                self.state='esc'; self.pending='\x1b'; i=stop+1
                continue
            ch=text[i]; i+=1
            if self.state in ('string', 'string_esc'):
                if ch in ('\x07', '\x18', '\x1a', '\x9c') or (self.state == 'string_esc' and ch == '\\'):
                    self.state = 'text'
                else: self.state = 'string_esc' if ch == '\x1b' else 'string'
            elif ch == '\x1b':
                self.pending = ch; self.state = 'esc'
            elif ch in ('\x18', '\x1a'):
                self.pending = ''; self.state = 'text'
            elif self.state == 'esc' and ch in ']P^_X':
                self.pending = ''; self.state = 'string'
            elif self.state == 'esc' and ch == '[':
                self.pending += ch; self.state = 'csi'
            elif ' ' <= ch <= '/' or (self.state == 'csi' and '0' <= ch <= '?'):
                self.pending += ch
                if len(self.pending) > 1024: self.pending = ''; self.state = 'text'
            elif ('@' <= ch <= '~' if self.state == 'csi' else '0' <= ch <= '~'):
                token = self.pending + ch
                if self.state != 'csi' or not (ch in 'tnc' or token.startswith(('\x1b[>', '\x1b[0%'))): out.append(token)
                self.pending = ''; self.state = 'text'
            elif ord(ch) < 32:
                out.append(ch)
            else:
                self.pending = ''; self.state = 'text'; out.append(ch)
        if final: self.pending = ''; self.state = 'text'
        return ''.join(out)

class Terminal(pyte.Screen):
    def __init__(self,*args):
        self.main_state=None
        super().__init__(*args)
    def select_graphic_rendition(self,*attrs,private=False):
        # pyte dispatches CSI ? ... m as SGR with private=True.
        # Private SGR is not a normal color command (e.g. XTQMODKEYS).
        # Ignore it without changing attributes or aborting the input stream.
        if not private:
            super().select_graphic_rendition(*attrs)
    def set_mode(self,*modes,**kwargs):
        if kwargs.get('private') and 1049 in modes and self.main_state is None:
            self.main_state=copy.deepcopy({k:v for k,v in self.__dict__.items() if k!='main_state'})
            self.reset()
        super().set_mode(*modes,**kwargs)
    def reset_mode(self,*modes,**kwargs):
        if kwargs.get('private') and 1049 in modes and self.main_state is not None:
            state=self.main_state; self.__dict__.clear(); self.__dict__.update(state); self.main_state=None
            self.dirty.update(range(self.lines))
        super().reset_mode(*modes,**kwargs)

# Only locally generated checkpoints are read, with a restricted unpickler.
class CheckpointReader(pickle.Unpickler):
    def find_class(self, module, name):
        if module == 'pyte.screens' and name in ('Char','Cursor','Savepoint','Margins','StaticDefaultDict'):
            return getattr(pyte.screens,name)
        raise pickle.UnpicklingError('Unsupported checkpoint type: '+module+'.'+name)

def freeze_state(state):
    result=dict(state)
    result['buffer']={y:(line.default,dict(line)) for y,line in state['buffer'].items()}
    if result.get('main_state') is not None: result['main_state']=freeze_state(result['main_state'])
    return result

def thaw_state(state, cols, rows):
    result=dict(state); buffer=Terminal(cols,rows).buffer
    for y,(default,cells) in state['buffer'].items():
        line=buffer[y]; line.default=default; line.update(cells)
    result['buffer']=buffer
    if result.get('main_state') is not None: result['main_state']=thaw_state(result['main_state'],cols,rows)
    return result

THEMES={
 'Dark': ('#111827','#e5e7eb',{}),
 'Light': ('#fafafa','#222222',dict(black='#111111',white='#555555',red='#a00000',green='#16702b',blue='#163ca5',brown='#886000',yellow='#886000',magenta='#8c237b',cyan='#00717a',brightblue='#2545b0',brightgreen='#16702b',brightyellow='#886000',brightwhite='#333333')),
 'Dracula': ('#282a36','#f8f8f2',dict(blue='#bd93f9',green='#50fa7b',brown='#f1fa8c',yellow='#f1fa8c',red='#ff5555',cyan='#8be9fd',magenta='#ff79c6')),
 'Solarized Dark': ('#002b36','#93a1a1',dict(blue='#268bd2',green='#859900',brown='#b58900',yellow='#b58900',red='#dc322f',cyan='#2aa198',magenta='#d33682')),
 'Original': ('#000000','#dddddd',{})}

def contrast_fg(fg,bg):
    def lum(c):
        v=[int(c[i:i+2],16)/255 for i in (1,3,5)]
        return sum(w*(x/12.92 if x<=.04045 else ((x+.055)/1.055)**2.4) for w,x in zip((.2126,.7152,.0722),v))
    def ratio(a,b):
        x,y=sorted((lum(a),lum(b))); return (y+.05)/(x+.05)
    if ratio(fg,bg)>=4.5: return fg
    target=max(('#000000','#ffffff'),key=lambda c:ratio(c,bg))
    for i in range(1,21):
        c='#'+''.join(f'{round(int(fg[j:j+2],16)*(1-i/20)+int(target[j:j+2],16)*i/20):02x}' for j in (1,3,5))
        if ratio(c,bg)>=4.5:return c
    return target

def row_data(line, columns):
    runs=[]; parts=[]; prev=None
    def add(c, count=1):
        nonlocal parts,prev
        style=(c.fg,c.bg,c.bold,c.italics,c.underscore,c.reverse,c.strikethrough)
        if style!=prev and parts:
            runs.append((''.join(parts),prev)); parts=[]
        parts.append(c.data*count); prev=style
    if hasattr(line,'default') and len(line)<columns//2:
        x=0
        for key in sorted(k for k in line if 0<=k<columns):
            if key>x:add(line.default,key-x)
            add(line[key]); x=key+1
        if x<columns:add(line.default,columns-x)
    else:
        for x in range(columns):
            c=line[x]; style=(c.fg,c.bg,c.bold,c.italics,c.underscore,c.reverse,c.strikethrough)
            if style!=prev and parts:
                runs.append((''.join(parts),prev)); parts=[]
            parts.append(c.data); prev=style
    if parts:runs.append((''.join(parts),prev))
    return runs

class IndexRow(dict):
    """Independent sparse copy of a pyte row (Char values are immutable)."""
    def __init__(self,line,columns):
        super().__init__(line); self.default=line.default; self.columns=columns; self.rendered=None
    def __missing__(self,key):return self.default
    def same(self,other):
        return self.columns==other.columns and self.default==other.default and dict.__eq__(self,other)
    def runs(self):
        if self.rendered is None:
            self.rendered=row_data(self,self.columns)
        return self.rendered


class IndexRows:
    """Exact frame-change detection, without eagerly constructing all styled runs.

    Compare identical sparse rows cheaply. For a different raw row, compare
    the very same row_data output as the reference indexer; raw inequality
    alone is NOT enough (e.g. explicit default cells). Once one rendered row
    differs, the screen is known to have changed. Still copy every dirty row
    so the next boundary is compared with the correct previous screen.
    """
    def __init__(self,screen):
        self.rows=[IndexRow(screen.buffer[y],screen.columns) for y in range(screen.lines)]
    def update(self,screen,full=False):
        old=self.rows; resized=len(old)!=screen.lines; changed=resized
        dirty=range(screen.lines) if full or resized else screen.dirty
        rows=[None]*screen.lines if resized else old
        for y in dirty:
            if not 0<=y<screen.lines:continue
            new=IndexRow(screen.buffer[y],screen.columns)
            previous=old[y] if y<len(old) else None
            if previous is not None and new.same(previous):
                rows[y]=previous
                continue
            if not changed and new.runs()!=previous.runs():changed=True
            rows[y]=new
        self.rows=rows
        return changed


PALETTE={'black':'#000000','red':'#bb0000','green':'#00bb00','brown':'#bbbb00','yellow':'#bbbb00','blue':'#5555ff','magenta':'#bb00bb','cyan':'#00bbbb','white':'#dddddd','brightblack':'#777777','brightred':'#ff5555','brightgreen':'#55ff55','brightyellow':'#ffff55','brightblue':'#8888ff','brightmagenta':'#ff55ff','brightcyan':'#55ffff','brightwhite':'#ffffff'}
def color(value,default):
    if value in PALETTE:return PALETTE[value]
    if re.fullmatch(r'[0-9a-fA-F]{6}',value):return '#'+value
    return default

def geometry_evidence(data):
    """Scan bytes, not terminal frames. Cursor addresses are only lower bounds."""
    regions=Counter(); widths=Counter(); ruler=Counter(); requested=Counter()
    max_col=max_row=0
    # Bounded patterns; mmap avoids loading or decoding a large file into RAM.
    pattern=re.compile(rb'\x1b\[(?:(?P<row>[0-9]{1,5});(?P<col>[0-9]{1,5})[Hf]|1;(?P<region>[0-9]{1,5})r|8;(?P<height>[0-9]{1,5});(?P<width>[0-9]{1,5})t)|~(?P<spaces> {19,499})(?=\x1b\[)')
    for match in pattern.finditer(data):
        if match['row'] is not None:
            y,x=int(match['row']),int(match['col'])
            max_row=max(max_row,y); max_col=max(max_col,x)
        elif match['region'] is not None:
            y=int(match['region']); max_row=max(max_row,y)
            if 5<=y<=200:regions[y]+=1
        elif match['height'] is not None:
            y,x=int(match['height']),int(match['width'])
            if 5<=y<=200 and 10<=x<=500:
                requested[(x,y)]+=1; max_row=max(max_row,y); max_col=max(max_col,x)
        else:widths[len(match['spaces'])+1]+=1
    # A Vim ruler followed by a relative move and Top/All/Bot or percentage
    # usually ends one cell before the right margin. This is a heuristic.
    for m in re.finditer(rb'\x1b\[([0-9]{1,3});([0-9]{1,3})H([0-9]{1,8},[0-9-]{1,8})\x1b\[([0-9]{1,3})C(Top|All|Bot|[0-9]{1,3}%)(?=\x1b|[\r\n]|$)',data):
        y,x=int(m[1]),int(m[2]); end=x+len(m[3])+int(m[4])+len(m[5])-1
        if 5<=y<=200 and 10<=end<500:
            max_col=max(max_col,end); max_row=max(max_row,y); ruler[end+1]+=1
    # Prefer the largest *credible* width, not the most frequent early one.
    candidates={x for x,n in widths.items() if n>=2}
    candidates.update(x for x,n in ruler.items() if n>=2 or (n and widths[x]))
    candidates.update(x for x,y in requested)
    # A single ruler can still provide a useful estimate when no other
    # evidence fits the lower bound (e.g. logs without tilde-filled rows).
    if not any(x>=max_col for x in candidates):candidates.update(ruler)
    credible=[x for x in candidates if x>=max_col]
    cols=max(credible) if credible else None
    heights=set(regions)|{y for x,y in requested}
    rows=max(heights) if heights and max(heights)>=max_row else None
    return {'cols':cols,'rows':rows,'min_cols':max_col,'min_rows':max_row,
            'widths':sorted(candidates),'heights':sorted(heights)}

def detect_geometry(data):
    evidence=geometry_evidence(data)
    return evidence['cols'],evidence['rows']

def scan_geometry(path, fallback_cols, fallback_rows):
    with open(path,'rb') as f:
        if os.fstat(f.fileno()).st_size:
            with mmap.mmap(f.fileno(),0,access=mmap.ACCESS_READ) as data:
                e=geometry_evidence(data)
        else:e=geometry_evidence(b'')
    # Unknown dimensions: never choose below an observed in-range address.
    c=e['cols'] or max(fallback_cols,min(500,e['min_cols']))
    r=e['rows'] or max(fallback_rows,min(200,e['min_rows']))
    notes=['auto: entire log']
    if not e['cols'] or not e['rows']:notes.append('dimensions partially estimated')
    if len(e['widths'])>1 or len(e['heights'])>1:notes.append('possible size changes; using one geometry')
    if e['min_cols']>500 or e['min_rows']>200:notes.append('address outside emulator limits')
    return c,r,' | '.join(notes),e

# Verify actual glyph advances: Tk can silently substitute a proportional font.
FONT_SAMPLE = "".join(chr(n) for n in range(32, 127))

def cell_width(font):
    widths = {font.measure(ch) for ch in FONT_SAMPLE}
    return next(iter(widths)) if len(widths) == 1 and min(widths) > 0 else None

def named_fixed_font(root, size, name):
    installed = {n.casefold(): n for n in tkfont.families(root)}
    name = installed.get(name.strip().casefold())
    if not name:
        return None
    font = tkfont.Font(root=root, family=name, size=size)
    if font.actual('family').casefold() != name.casefold():
        return None
    return font if cell_width(font) is not None else None

def terminal_font(root, size=10, preferred=None):
    installed = {name.casefold(): name for name in tkfont.families(root)}
    fixed = tkfont.nametofont('TkFixedFont', root=root).actual('family')
    if sys.platform == 'win32':
        candidates = ['Consolas', 'Cascadia Mono', 'Lucida Console', 'Courier New', fixed, 'DejaVu Sans Mono', 'Liberation Mono']
    else:
        candidates = ['DejaVu Sans Mono', 'Liberation Mono', 'Noto Sans Mono', fixed, 'Courier New', 'Consolas']
    if preferred: candidates.insert(0, preferred)
    candidates.extend(installed.values())
    seen = set()
    for name in candidates:
        key = name.casefold()
        if key in seen or key not in installed: continue
        seen.add(key)
        font = tkfont.Font(root=root, family=installed[key], size=size, weight='normal', slant='roman')
        if cell_width(font) is not None: return font
    raise RuntimeError('No fixed-width terminal font available. Install a monospace font.')

def configure_cell_style(font, base, bold, italic, underline, strike):
    font.configure(family=base.actual('family'), size=base.cget('size'), weight='bold' if bold else 'normal', slant='italic' if italic else 'roman', underline=underline, overstrike=strike)
    # Some font families substitute a different face for bold/italic.
    if cell_width(font) != cell_width(base):
        font.configure(weight='normal', slant='roman')

# File I/O is independent of the periodic screen snapshot interval.
READ_CHUNK = 65536
ANCHOR_STRIDE = 262144
ANCHOR_LIMIT = 64 * 1024 * 1024
# Preserve content before erasure/reset/buffer change and after a Vim redraw.
# Parse whole ESC control strings first so embedded control-looking text is not an event.
REPLAY_CONTROL = re.compile(rb'\x1b(?:\[[0-?]*[ -/]*[@-~]|[\]P^_X][\s\S]*?(?:\x1b\\|[\x07\x18\x1a]|\Z)|[ -/]*[0-~])|\x0c')
UNIT_UTF8 = re.compile(rb'\x1b(?:\[[0-?]*[ -/]*[@-~]|[\]P^_X][\s\S]*?(?:\x1b\\|[\x07\x18\x1a]|\Z)|[ -/]*[0-~])|[\xc2-\xdf][\x80-\xbf]|[\xe0-\xef][\x80-\xbf]{2}|[\xf0-\xf4][\x80-\xbf]{3}|[\s\S]')
UNIT_SINGLE = re.compile(rb'\x1b(?:\[[0-?]*[ -/]*[@-~]|[\]P^_X][\s\S]*?(?:\x1b\\|[\x07\x18\x1a]|\Z)|[ -/]*[0-~])|[\s\S]')


def screen_events(data, start=0, end=None):
    """Yield exact byte boundaries (before destructive operations, after redraw)."""
    end=len(data) if end is None else end
    for hit in REPLAY_CONTROL.finditer(data,start,end):
        token=hit.group()
        destructive=(token in (b'\x1bc',b'\x0c') or
                     re.fullmatch(rb'\x1b\[(?:[0-3]?J|\?(?:[0-9]+;)*(?:47|1047|1049)(?:;[0-9]+)*[hl])',token))
        visible=re.fullmatch(rb'\x1b\[\?(?:[0-9]+;)*25(?:;[0-9]+)*h',token)
        if destructive:yield hit.start(),True
        if visible or destructive:yield hit.end(),True


def replay_boundaries(data,start,end,interval):
    """Merge global periodic offsets and semantic offsets, without duplicate events."""
    events=iter(screen_events(data,start,end)); event=next(events,None)
    periodic=min(end,(start//interval+1)*interval)
    last=start
    while last<end or event is not None:
        pos=min(periodic,event[0]) if event is not None else periodic
        force=False
        while event is not None and event[0]==pos:
            force=True; event=next(events,None)
        regular=pos==periodic
        if pos>last or force:yield pos,force,regular
        last=pos
        if regular:
            if pos==end:break
            periodic=min(end,periodic+interval)


def safe_anchor_files(folder,target):
    if folder is None:return []
    return [(int(p.stem),p) for p in Path(folder).glob('*.cp') if p.stem.isdigit() and int(p.stem)<=target]


def store_anchor(folder,offset,screen,decoder,stream,number):
    """Temporary full emulator state, never a permanent frame cache."""
    if folder is None:return
    folder=Path(folder); path=folder/(str(offset)+'.cp')
    if path.exists():return
    tmp=folder/(str(offset)+'.'+str(os.getpid())+'.tmp')
    data=zlib.compress(pickle.dumps((freeze_state(screen.__dict__),decoder.getstate(),stream.use_utf8,number),protocol=4),1)
    try:
        tmp.write_bytes(data); os.replace(tmp,path)
        files=[]
        for f in folder.glob('*.cp'):
            try:st=f.stat(); files.append((st.st_mtime_ns,st.st_size,f))
            except OSError:pass
        size=sum(item[1] for item in files)
        for _,n,f in sorted(files):
            if size<=ANCHOR_LIMIT:break
            try:f.unlink(); size-=n
            except OSError:pass
    finally:tmp.unlink(missing_ok=True)


class UnitNavigator:
    """A small rolling index of Unicode characters / complete escape sequences."""
    def __init__(self,path,encoding):
        self.path=path; self.pattern=UNIT_UTF8 if codecs.lookup(encoding).name in ('utf-8','utf-8-sig') else UNIT_SINGLE
        self.boundaries=[]
    def move(self,origin,n,safe_offsets=()):
        size=os.path.getsize(self.path); origin=max(0,min(size,origin))
        if not n or not size:return origin
        def lookup():
            if not self.boundaries or not self.boundaries[0]<=origin<=self.boundaries[-1]:return None
            j=(bisect.bisect_right(self.boundaries,origin)+n-1 if n>0 else bisect.bisect_left(self.boundaries,origin)+n)
            if j<0:return 0 if self.boundaries[0]==0 else None
            if j>=len(self.boundaries):return size if self.boundaries[-1]==size else None
            return self.boundaries[j]
        got=lookup()
        if got is not None:return got
        # Start from a parser-safe anchor, retaining only a bounded window of units.
        from collections import deque
        distance=max(65536,abs(n)*8); start=max([0]+[x for x in safe_offsets if x<=max(0,origin-distance)])
        before=deque([start],maxlen=max(65536,abs(n)+1)); after=[]
        with open(self.path,'rb') as f, mmap.mmap(f.fileno(),0,access=mmap.ACCESS_READ) as data:
            for m in self.pattern.finditer(data,start):
                pos=m.end()
                if pos<=origin:before.append(pos)
                else:
                    after.append(pos)
                    if len(after)>=max(65536,abs(n)):break
        self.boundaries=list(before)+after
        got=lookup()
        # An anchor may follow a very long control string: retry from zero if needed.
        if got is None and start:
            self.boundaries=[]; return self.move(origin,n,())
        return origin if got is None else got


class FineReplay:
    """Independent exact-byte preview, using only trusted compatible checkpoints."""
    stride=65536
    def __init__(self,path,params,cp_dir,total,cp_enabled):
        self.path=path; self.params=dict(params); self.cp_dir=cp_dir; self.total=total
        self.cp_enabled=cp_enabled; self.anchors={}; self.disk_anchors=None; self.offset=0; self.reset(0)

    def reset(self,target):
        c,r=int(self.params['cols']),int(self.params['rows'])
        self.screen=Terminal(c,r); self.decoder=codecs.getincrementaldecoder(self.params['enc'])(errors='replace')
        self.filter=Filter(); self.offset=0; self.finalized=False
        utf8=not self.params['graphics']
        choices={offset:None for offset in self.anchors if offset<=target}
        if self.disk_anchors is not None:
            for offset,path in safe_anchor_files(self.disk_anchors,target):choices.setdefault(offset,path)
        if self.cp_enabled:
            for path in self.cp_dir.glob('*.cp'):
                if path.stem.isdigit() and 0<int(path.stem)<=target:
                    choices.setdefault(int(path.stem),path)
        for offset,path in sorted(choices.items(),reverse=True):
            try:
                if path is None:state,dec,use_utf8,number=copy.deepcopy(self.anchors[offset])
                else:state,dec,use_utf8,number=read_checkpoint(path)
                if (state['columns'],state['lines'])!=(c,r):continue
                restored=thaw_state(state,c,r)
                self.decoder.setstate(dec)
                self.screen.__dict__.update(restored); self.offset=offset; utf8=use_utf8
                break
            except Exception:continue
        self.stream=pyte.Stream(self.screen); self.stream.use_utf8=utf8

    def begin(self,target):
        target=max(0,min(self.total,int(target)))
        if target<self.offset:
            self.reset(target)
        elif target>self.offset:
            # Reuse an in-memory anchor or an existing checkpoint ahead of us.
            if any(self.offset<off<=target for off in self.anchors) or (self.disk_anchors is not None and target>self.offset+self.stride and any(self.offset<off for off,_ in safe_anchor_files(self.disk_anchors,target))) or (self.cp_enabled and target>self.offset+self.stride and any(p.stem.isdigit() and self.offset<int(p.stem)<=target for p in self.cp_dir.glob('*.cp'))):self.reset(target)
        return target

    def remember_anchor(self,offset,screen,decoder,stream):
        self.anchors[offset]=copy.deepcopy((freeze_state(screen.__dict__),decoder.getstate(),stream.use_utf8,1))
        while len(self.anchors)>8:del self.anchors[next(iter(self.anchors))]

    def advance_to(self,target,deadline):
        # Short slices keep the GUI responsive. Partial UTF-8/ANSI stays in
        # the incremental decoder/filter rather than becoming visible garbage.
        with open(self.path,'rb') as f:
            f.seek(self.offset)
            while self.offset<target and time.monotonic()<deadline:
                next_anchor=(self.offset//self.stride+1)*self.stride
                block=f.read(min(16384,target-self.offset,next_anchor-self.offset))
                if not block:raise OSError('Log changed during byte preview')
                self.stream.feed(self.filter.feed(self.decoder.decode(block)))
                self.offset+=len(block)
                if self.offset==next_anchor and self.filter.state=='text' and not self.decoder.getstate()[0]:
                    near_target=target-self.offset<=4*self.stride
                    if near_target or self.offset%(4*ANCHOR_STRIDE)==0:
                        self.remember_anchor(self.offset,self.screen,self.decoder,self.stream)
                        if self.disk_anchors is not None and self.offset%ANCHOR_STRIDE==0:
                            try:store_anchor(self.disk_anchors,self.offset,self.screen,self.decoder,self.stream,1)
                            except Exception:pass
        if self.offset==self.total and not self.finalized:
            self.stream.feed(self.filter.feed(self.decoder.decode(b'',final=True),final=True)); self.finalized=True
        return self.offset==target

    def rows(self):
        return [row_data(self.screen.buffer[y],self.screen.columns) for y in range(self.screen.lines)]


def encode_screen_rows(rows, cached):
    """Rows are replaced, not mutated, by advance(); reuse their JSON bytes."""
    result=[]; entries=[]
    for i,row in enumerate(rows):
        if i<len(cached) and cached[i][0] is row:encoded=cached[i][1]
        else:encoded=json.dumps(row,ensure_ascii=False,separators=(',',':')).encode('utf-8')
        result.append(encoded); entries.append((row,encoded))
    return b'['+b','.join(result)+b']',entries


def plan_segments(total, points, allow_tail, occupied=()):
    """Only close intervals with a known end state; never overlap active jobs."""
    points=sorted({0,*[p for p in points if 0<p<total],*([total] if allow_tail and total else [])})
    return [(a,b) for a,b in zip(points,points[1:])
            if not any(a<y and b>x for x,y in occupied)]


def covered_bytes(ranges, total):
    """Union length, not sum: active and background caches can overlap."""
    end=0; count=0
    for a,b in sorted((max(0,a),min(total,b)) for a,b in ranges if b>a):
        if b>max(end,a):count+=b-max(end,a)
        end=max(end,b)
    return count


def write_progress(path, payload):
    # Readers see complete JSON even while a subprocess updates it.
    if path is None:return
    tmp=path.with_suffix('.progress.tmp')
    tmp.write_text(json.dumps(payload),encoding='utf-8')
    try:os.replace(tmp,path)
    except PermissionError:
        # Windows may briefly lock the destination during a concurrent read.
        tmp.unlink(missing_ok=True)


def read_progress(path):
    try:return json.loads(path.read_text(encoding='utf-8'))
    except (OSError,ValueError):return {}


def worker_command(kind,args):
    return ([sys.executable] if getattr(sys,'frozen',False) else
            [sys.executable,str(Path(__file__).resolve())])+[kind,json.dumps(args)]


def schedule_segment_retry(app, job, now):
    """Keep the failed interval visible until its next bounded retry starts."""
    if not hasattr(app,'parallel_retry_counts'):app.parallel_retry_counts={}
    if not hasattr(app,'parallel_retry_due'):app.parallel_retry_due={}
    app.parallel_failed.add(job)
    count=app.parallel_retry_counts.get(job,0)
    if count<2:
        app.parallel_retry_counts[job]=count+1
        app.parallel_retry_due[job]=now+(1 if count==0 else 3)
    else:
        app.parallel_retry_due.pop(job,None)


def retry_failed_segments(app, job=None):
    """Reset retry budgets only for explicitly selected failed intervals."""
    failed=getattr(app,'parallel_failed',set())
    jobs=list(failed) if job is None else ([job] if job in failed else [])
    if not hasattr(app,'parallel_retry_counts'):app.parallel_retry_counts={}
    if not hasattr(app,'parallel_retry_due'):app.parallel_retry_due={}
    now=time.monotonic()
    for item in jobs:
        app.parallel_retry_counts[item]=0
        app.parallel_retry_due[item]=now
    return len(jobs)


APP_NAME = "Terminal Log Replayer"
APP_VERSION = "30"
PROJECT_URL = "https://github.com/faramir/terminal_log_replayer"
PROJECT_AUTHOR = "faramir"

PROJECT_LICENSE = """BSD 3-Clause License

Copyright (c) 2026, faramir

Redistribution and use in source and binary forms, with or without
modification, are permitted provided that the following conditions are met:

1. Redistributions of source code must retain the above copyright notice,
   this list of conditions and the following disclaimer.

2. Redistributions in binary form must reproduce the above copyright notice,
   this list of conditions and the following disclaimer in the documentation
   and/or other materials provided with the distribution.

3. Neither the name of the copyright holder nor the names of its
   contributors may be used to endorse or promote products derived from
   this software without specific prior written permission.

THIS SOFTWARE IS PROVIDED BY THE COPYRIGHT HOLDERS AND CONTRIBUTORS "AS IS"
AND ANY EXPRESS OR IMPLIED WARRANTIES, INCLUDING, BUT NOT LIMITED TO, THE
IMPLIED WARRANTIES OF MERCHANTABILITY AND FITNESS FOR A PARTICULAR PURPOSE
ARE DISCLAIMED. IN NO EVENT SHALL THE COPYRIGHT HOLDER OR CONTRIBUTORS BE
LIABLE FOR ANY DIRECT, INDIRECT, INCIDENTAL, SPECIAL, EXEMPLARY, OR
CONSEQUENTIAL DAMAGES (INCLUDING, BUT NOT LIMITED TO, PROCUREMENT OF
SUBSTITUTE GOODS OR SERVICES; LOSS OF USE, DATA, OR PROFITS; OR BUSINESS
INTERRUPTION) HOWEVER CAUSED AND ON ANY THEORY OF LIABILITY, WHETHER IN
CONTRACT, STRICT LIABILITY, OR TORT (INCLUDING NEGLIGENCE OR OTHERWISE)
ARISING IN ANY WAY OUT OF THE USE OF THIS SOFTWARE, EVEN IF ADVISED OF THE
POSSIBILITY OF SUCH DAMAGE.
"""
GPL_LICENSE = """                    GNU GENERAL PUBLIC LICENSE
                       Version 3, 29 June 2007

 Copyright (C) 2007 Free Software Foundation, Inc. <https://fsf.org/>
 Everyone is permitted to copy and distribute verbatim copies
 of this license document, but changing it is not allowed.

                            Preamble

  The GNU General Public License is a free, copyleft license for
software and other kinds of works.

  The licenses for most software and other practical works are designed
to take away your freedom to share and change the works.  By contrast,
the GNU General Public License is intended to guarantee your freedom to
share and change all versions of a program--to make sure it remains free
software for all its users.  We, the Free Software Foundation, use the
GNU General Public License for most of our software; it applies also to
any other work released this way by its authors.  You can apply it to
your programs, too.

  When we speak of free software, we are referring to freedom, not
price.  Our General Public Licenses are designed to make sure that you
have the freedom to distribute copies of free software (and charge for
them if you wish), that you receive source code or can get it if you
want it, that you can change the software or use pieces of it in new
free programs, and that you know you can do these things.

  To protect your rights, we need to prevent others from denying you
these rights or asking you to surrender the rights.  Therefore, you have
certain responsibilities if you distribute copies of the software, or if
you modify it: responsibilities to respect the freedom of others.

  For example, if you distribute copies of such a program, whether
gratis or for a fee, you must pass on to the recipients the same
freedoms that you received.  You must make sure that they, too, receive
or can get the source code.  And you must show them these terms so they
know their rights.

  Developers that use the GNU GPL protect your rights with two steps:
(1) assert copyright on the software, and (2) offer you this License
giving you legal permission to copy, distribute and/or modify it.

  For the developers' and authors' protection, the GPL clearly explains
that there is no warranty for this free software.  For both users' and
authors' sake, the GPL requires that modified versions be marked as
changed, so that their problems will not be attributed erroneously to
authors of previous versions.

  Some devices are designed to deny users access to install or run
modified versions of the software inside them, although the manufacturer
can do so.  This is fundamentally incompatible with the aim of
protecting users' freedom to change the software.  The systematic
pattern of such abuse occurs in the area of products for individuals to
use, which is precisely where it is most unacceptable.  Therefore, we
have designed this version of the GPL to prohibit the practice for those
products.  If such problems arise substantially in other domains, we
stand ready to extend this provision to those domains in future versions
of the GPL, as needed to protect the freedom of users.

  Finally, every program is threatened constantly by software patents.
States should not allow patents to restrict development and use of
software on general-purpose computers, but in those that do, we wish to
avoid the special danger that patents applied to a free program could
make it effectively proprietary.  To prevent this, the GPL assures that
patents cannot be used to render the program non-free.

  The precise terms and conditions for copying, distribution and
modification follow.

                       TERMS AND CONDITIONS

  0. Definitions.

  "This License" refers to version 3 of the GNU General Public License.

  "Copyright" also means copyright-like laws that apply to other kinds of
works, such as semiconductor masks.

  "The Program" refers to any copyrightable work licensed under this
License.  Each licensee is addressed as "you".  "Licensees" and
"recipients" may be individuals or organizations.

  To "modify" a work means to copy from or adapt all or part of the work
in a fashion requiring copyright permission, other than the making of an
exact copy.  The resulting work is called a "modified version" of the
earlier work or a work "based on" the earlier work.

  A "covered work" means either the unmodified Program or a work based
on the Program.

  To "propagate" a work means to do anything with it that, without
permission, would make you directly or secondarily liable for
infringement under applicable copyright law, except executing it on a
computer or modifying a private copy.  Propagation includes copying,
distribution (with or without modification), making available to the
public, and in some countries other activities as well.

  To "convey" a work means any kind of propagation that enables other
parties to make or receive copies.  Mere interaction with a user through
a computer network, with no transfer of a copy, is not conveying.

  An interactive user interface displays "Appropriate Legal Notices"
to the extent that it includes a convenient and prominently visible
feature that (1) displays an appropriate copyright notice, and (2)
tells the user that there is no warranty for the work (except to the
extent that warranties are provided), that licensees may convey the
work under this License, and how to view a copy of this License.  If
the interface presents a list of user commands or options, such as a
menu, a prominent item in the list meets this criterion.

  1. Source Code.

  The "source code" for a work means the preferred form of the work
for making modifications to it.  "Object code" means any non-source
form of a work.

  A "Standard Interface" means an interface that either is an official
standard defined by a recognized standards body, or, in the case of
interfaces specified for a particular programming language, one that
is widely used among developers working in that language.

  The "System Libraries" of an executable work include anything, other
than the work as a whole, that (a) is included in the normal form of
packaging a Major Component, but which is not part of that Major
Component, and (b) serves only to enable use of the work with that
Major Component, or to implement a Standard Interface for which an
implementation is available to the public in source code form.  A
"Major Component", in this context, means a major essential component
(kernel, window system, and so on) of the specific operating system
(if any) on which the executable work runs, or a compiler used to
produce the work, or an object code interpreter used to run it.

  The "Corresponding Source" for a work in object code form means all
the source code needed to generate, install, and (for an executable
work) run the object code and to modify the work, including scripts to
control those activities.  However, it does not include the work's
System Libraries, or general-purpose tools or generally available free
programs which are used unmodified in performing those activities but
which are not part of the work.  For example, Corresponding Source
includes interface definition files associated with source files for
the work, and the source code for shared libraries and dynamically
linked subprograms that the work is specifically designed to require,
such as by intimate data communication or control flow between those
subprograms and other parts of the work.

  The Corresponding Source need not include anything that users
can regenerate automatically from other parts of the Corresponding
Source.

  The Corresponding Source for a work in source code form is that
same work.

  2. Basic Permissions.

  All rights granted under this License are granted for the term of
copyright on the Program, and are irrevocable provided the stated
conditions are met.  This License explicitly affirms your unlimited
permission to run the unmodified Program.  The output from running a
covered work is covered by this License only if the output, given its
content, constitutes a covered work.  This License acknowledges your
rights of fair use or other equivalent, as provided by copyright law.

  You may make, run and propagate covered works that you do not
convey, without conditions so long as your license otherwise remains
in force.  You may convey covered works to others for the sole purpose
of having them make modifications exclusively for you, or provide you
with facilities for running those works, provided that you comply with
the terms of this License in conveying all material for which you do
not control copyright.  Those thus making or running the covered works
for you must do so exclusively on your behalf, under your direction
and control, on terms that prohibit them from making any copies of
your copyrighted material outside their relationship with you.

  Conveying under any other circumstances is permitted solely under
the conditions stated below.  Sublicensing is not allowed; section 10
makes it unnecessary.

  3. Protecting Users' Legal Rights From Anti-Circumvention Law.

  No covered work shall be deemed part of an effective technological
measure under any applicable law fulfilling obligations under article
11 of the WIPO copyright treaty adopted on 20 December 1996, or
similar laws prohibiting or restricting circumvention of such
measures.

  When you convey a covered work, you waive any legal power to forbid
circumvention of technological measures to the extent such circumvention
is effected by exercising rights under this License with respect to
the covered work, and you disclaim any intention to limit operation or
modification of the work as a means of enforcing, against the work's
users, your or third parties' legal rights to forbid circumvention of
technological measures.

  4. Conveying Verbatim Copies.

  You may convey verbatim copies of the Program's source code as you
receive it, in any medium, provided that you conspicuously and
appropriately publish on each copy an appropriate copyright notice;
keep intact all notices stating that this License and any
non-permissive terms added in accord with section 7 apply to the code;
keep intact all notices of the absence of any warranty; and give all
recipients a copy of this License along with the Program.

  You may charge any price or no price for each copy that you convey,
and you may offer support or warranty protection for a fee.

  5. Conveying Modified Source Versions.

  You may convey a work based on the Program, or the modifications to
produce it from the Program, in the form of source code under the
terms of section 4, provided that you also meet all of these conditions:

    a) The work must carry prominent notices stating that you modified
    it, and giving a relevant date.

    b) The work must carry prominent notices stating that it is
    released under this License and any conditions added under section
    7.  This requirement modifies the requirement in section 4 to
    "keep intact all notices".

    c) You must license the entire work, as a whole, under this
    License to anyone who comes into possession of a copy.  This
    License will therefore apply, along with any applicable section 7
    additional terms, to the whole of the work, and all its parts,
    regardless of how they are packaged.  This License gives no
    permission to license the work in any other way, but it does not
    invalidate such permission if you have separately received it.

    d) If the work has interactive user interfaces, each must display
    Appropriate Legal Notices; however, if the Program has interactive
    interfaces that do not display Appropriate Legal Notices, your
    work need not make them do so.

  A compilation of a covered work with other separate and independent
works, which are not by their nature extensions of the covered work,
and which are not combined with it such as to form a larger program,
in or on a volume of a storage or distribution medium, is called an
"aggregate" if the compilation and its resulting copyright are not
used to limit the access or legal rights of the compilation's users
beyond what the individual works permit.  Inclusion of a covered work
in an aggregate does not cause this License to apply to the other
parts of the aggregate.

  6. Conveying Non-Source Forms.

  You may convey a covered work in object code form under the terms
of sections 4 and 5, provided that you also convey the
machine-readable Corresponding Source under the terms of this License,
in one of these ways:

    a) Convey the object code in, or embodied in, a physical product
    (including a physical distribution medium), accompanied by the
    Corresponding Source fixed on a durable physical medium
    customarily used for software interchange.

    b) Convey the object code in, or embodied in, a physical product
    (including a physical distribution medium), accompanied by a
    written offer, valid for at least three years and valid for as
    long as you offer spare parts or customer support for that product
    model, to give anyone who possesses the object code either (1) a
    copy of the Corresponding Source for all the software in the
    product that is covered by this License, on a durable physical
    medium customarily used for software interchange, for a price no
    more than your reasonable cost of physically performing this
    conveying of source, or (2) access to copy the
    Corresponding Source from a network server at no charge.

    c) Convey individual copies of the object code with a copy of the
    written offer to provide the Corresponding Source.  This
    alternative is allowed only occasionally and noncommercially, and
    only if you received the object code with such an offer, in accord
    with subsection 6b.

    d) Convey the object code by offering access from a designated
    place (gratis or for a charge), and offer equivalent access to the
    Corresponding Source in the same way through the same place at no
    further charge.  You need not require recipients to copy the
    Corresponding Source along with the object code.  If the place to
    copy the object code is a network server, the Corresponding Source
    may be on a different server (operated by you or a third party)
    that supports equivalent copying facilities, provided you maintain
    clear directions next to the object code saying where to find the
    Corresponding Source.  Regardless of what server hosts the
    Corresponding Source, you remain obligated to ensure that it is
    available for as long as needed to satisfy these requirements.

    e) Convey the object code using peer-to-peer transmission, provided
    you inform other peers where the object code and Corresponding
    Source of the work are being offered to the general public at no
    charge under subsection 6d.

  A separable portion of the object code, whose source code is excluded
from the Corresponding Source as a System Library, need not be
included in conveying the object code work.

  A "User Product" is either (1) a "consumer product", which means any
tangible personal property which is normally used for personal, family,
or household purposes, or (2) anything designed or sold for incorporation
into a dwelling.  In determining whether a product is a consumer product,
doubtful cases shall be resolved in favor of coverage.  For a particular
product received by a particular user, "normally used" refers to a
typical or common use of that class of product, regardless of the status
of the particular user or of the way in which the particular user
actually uses, or expects or is expected to use, the product.  A product
is a consumer product regardless of whether the product has substantial
commercial, industrial or non-consumer uses, unless such uses represent
the only significant mode of use of the product.

  "Installation Information" for a User Product means any methods,
procedures, authorization keys, or other information required to install
and execute modified versions of a covered work in that User Product from
a modified version of its Corresponding Source.  The information must
suffice to ensure that the continued functioning of the modified object
code is in no case prevented or interfered with solely because
modification has been made.

  If you convey an object code work under this section in, or with, or
specifically for use in, a User Product, and the conveying occurs as
part of a transaction in which the right of possession and use of the
User Product is transferred to the recipient in perpetuity or for a
fixed term (regardless of how the transaction is characterized), the
Corresponding Source conveyed under this section must be accompanied
by the Installation Information.  But this requirement does not apply
if neither you nor any third party retains the ability to install
modified object code on the User Product (for example, the work has
been installed in ROM).

  The requirement to provide Installation Information does not include a
requirement to continue to provide support service, warranty, or updates
for a work that has been modified or installed by the recipient, or for
the User Product in which it has been modified or installed.  Access to a
network may be denied when the modification itself materially and
adversely affects the operation of the network or violates the rules and
protocols for communication across the network.

  Corresponding Source conveyed, and Installation Information provided,
in accord with this section must be in a format that is publicly
documented (and with an implementation available to the public in
source code form), and must require no special password or key for
unpacking, reading or copying.

  7. Additional Terms.

  "Additional permissions" are terms that supplement the terms of this
License by making exceptions from one or more of its conditions.
Additional permissions that are applicable to the entire Program shall
be treated as though they were included in this License, to the extent
that they are valid under applicable law.  If additional permissions
apply only to part of the Program, that part may be used separately
under those permissions, but the entire Program remains governed by
this License without regard to the additional permissions.

  When you convey a copy of a covered work, you may at your option
remove any additional permissions from that copy, or from any part of
it.  (Additional permissions may be written to require their own
removal in certain cases when you modify the work.)  You may place
additional permissions on material, added by you to a covered work,
for which you have or can give appropriate copyright permission.

  Notwithstanding any other provision of this License, for material you
add to a covered work, you may (if authorized by the copyright holders of
that material) supplement the terms of this License with terms:

    a) Disclaiming warranty or limiting liability differently from the
    terms of sections 15 and 16 of this License; or

    b) Requiring preservation of specified reasonable legal notices or
    author attributions in that material or in the Appropriate Legal
    Notices displayed by works containing it; or

    c) Prohibiting misrepresentation of the origin of that material, or
    requiring that modified versions of such material be marked in
    reasonable ways as different from the original version; or

    d) Limiting the use for publicity purposes of names of licensors or
    authors of the material; or

    e) Declining to grant rights under trademark law for use of some
    trade names, trademarks, or service marks; or

    f) Requiring indemnification of licensors and authors of that
    material by anyone who conveys the material (or modified versions of
    it) with contractual assumptions of liability to the recipient, for
    any liability that these contractual assumptions directly impose on
    those licensors and authors.

  All other non-permissive additional terms are considered "further
restrictions" within the meaning of section 10.  If the Program as you
received it, or any part of it, contains a notice stating that it is
governed by this License along with a term that is a further
restriction, you may remove that term.  If a license document contains
a further restriction but permits relicensing or conveying under this
License, you may add to a covered work material governed by the terms
of that license document, provided that the further restriction does
not survive such relicensing or conveying.

  If you add terms to a covered work in accord with this section, you
must place, in the relevant source files, a statement of the
additional terms that apply to those files, or a notice indicating
where to find the applicable terms.

  Additional terms, permissive or non-permissive, may be stated in the
form of a separately written license, or stated as exceptions;
the above requirements apply either way.

  8. Termination.

  You may not propagate or modify a covered work except as expressly
provided under this License.  Any attempt otherwise to propagate or
modify it is void, and will automatically terminate your rights under
this License (including any patent licenses granted under the third
paragraph of section 11).

  However, if you cease all violation of this License, then your
license from a particular copyright holder is reinstated (a)
provisionally, unless and until the copyright holder explicitly and
finally terminates your license, and (b) permanently, if the copyright
holder fails to notify you of the violation by some reasonable means
prior to 60 days after the cessation.

  Moreover, your license from a particular copyright holder is
reinstated permanently if the copyright holder notifies you of the
violation by some reasonable means, this is the first time you have
received notice of violation of this License (for any work) from that
copyright holder, and you cure the violation prior to 30 days after
your receipt of the notice.

  Termination of your rights under this section does not terminate the
licenses of parties who have received copies or rights from you under
this License.  If your rights have been terminated and not permanently
reinstated, you do not qualify to receive new licenses for the same
material under section 10.

  9. Acceptance Not Required for Having Copies.

  You are not required to accept this License in order to receive or
run a copy of the Program.  Ancillary propagation of a covered work
occurring solely as a consequence of using peer-to-peer transmission
to receive a copy likewise does not require acceptance.  However,
nothing other than this License grants you permission to propagate or
modify any covered work.  These actions infringe copyright if you do
not accept this License.  Therefore, by modifying or propagating a
covered work, you indicate your acceptance of this License to do so.

  10. Automatic Licensing of Downstream Recipients.

  Each time you convey a covered work, the recipient automatically
receives a license from the original licensors, to run, modify and
propagate that work, subject to this License.  You are not responsible
for enforcing compliance by third parties with this License.

  An "entity transaction" is a transaction transferring control of an
organization, or substantially all assets of one, or subdividing an
organization, or merging organizations.  If propagation of a covered
work results from an entity transaction, each party to that
transaction who receives a copy of the work also receives whatever
licenses to the work the party's predecessor in interest had or could
give under the previous paragraph, plus a right to possession of the
Corresponding Source of the work from the predecessor in interest, if
the predecessor has it or can get it with reasonable efforts.

  You may not impose any further restrictions on the exercise of the
rights granted or affirmed under this License.  For example, you may
not impose a license fee, royalty, or other charge for exercise of
rights granted under this License, and you may not initiate litigation
(including a cross-claim or counterclaim in a lawsuit) alleging that
any patent claim is infringed by making, using, selling, offering for
sale, or importing the Program or any portion of it.

  11. Patents.

  A "contributor" is a copyright holder who authorizes use under this
License of the Program or a work on which the Program is based.  The
work thus licensed is called the contributor's "contributor version".

  A contributor's "essential patent claims" are all patent claims
owned or controlled by the contributor, whether already acquired or
hereafter acquired, that would be infringed by some manner, permitted
by this License, of making, using, or selling its contributor version,
but do not include claims that would be infringed only as a
consequence of further modification of the contributor version.  For
purposes of this definition, "control" includes the right to grant
patent sublicenses in a manner consistent with the requirements of
this License.

  Each contributor grants you a non-exclusive, worldwide, royalty-free
patent license under the contributor's essential patent claims, to
make, use, sell, offer for sale, import and otherwise run, modify and
propagate the contents of its contributor version.

  In the following three paragraphs, a "patent license" is any express
agreement or commitment, however denominated, not to enforce a patent
(such as an express permission to practice a patent or covenant not to
sue for patent infringement).  To "grant" such a patent license to a
party means to make such an agreement or commitment not to enforce a
patent against the party.

  If you convey a covered work, knowingly relying on a patent license,
and the Corresponding Source of the work is not available for anyone
to copy, free of charge and under the terms of this License, through a
publicly available network server or other readily accessible means,
then you must either (1) cause the Corresponding Source to be so
available, or (2) arrange to deprive yourself of the benefit of the
patent license for this particular work, or (3) arrange, in a manner
consistent with the requirements of this License, to extend the patent
license to downstream recipients.  "Knowingly relying" means you have
actual knowledge that, but for the patent license, your conveying the
covered work in a country, or your recipient's use of the covered work
in a country, would infringe one or more identifiable patents in that
country that you have reason to believe are valid.

  If, pursuant to or in connection with a single transaction or
arrangement, you convey, or propagate by procuring conveyance of, a
covered work, and grant a patent license to some of the parties
receiving the covered work authorizing them to use, propagate, modify
or convey a specific copy of the covered work, then the patent license
you grant is automatically extended to all recipients of the covered
work and works based on it.

  A patent license is "discriminatory" if it does not include within
the scope of its coverage, prohibits the exercise of, or is
conditioned on the non-exercise of one or more of the rights that are
specifically granted under this License.  You may not convey a covered
work if you are a party to an arrangement with a third party that is
in the business of distributing software, under which you make payment
to the third party based on the extent of your activity of conveying
the work, and under which the third party grants, to any of the
parties who would receive the covered work from you, a discriminatory
patent license (a) in connection with copies of the covered work
conveyed by you (or copies made from those copies), or (b) primarily
for and in connection with specific products or compilations that
contain the covered work, unless you entered into that arrangement,
or that patent license was granted, prior to 28 March 2007.

  Nothing in this License shall be construed as excluding or limiting
any implied license or other defenses to infringement that may
otherwise be available to you under applicable patent law.

  12. No Surrender of Others' Freedom.

  If conditions are imposed on you (whether by court order, agreement or
otherwise) that contradict the conditions of this License, they do not
excuse you from the conditions of this License.  If you cannot convey a
covered work so as to satisfy simultaneously your obligations under this
License and any other pertinent obligations, then as a consequence you may
not convey it at all.  For example, if you agree to terms that obligate you
to collect a royalty for further conveying from those to whom you convey
the Program, the only way you could satisfy both those terms and this
License would be to refrain entirely from conveying the Program.

  13. Use with the GNU Affero General Public License.

  Notwithstanding any other provision of this License, you have
permission to link or combine any covered work with a work licensed
under version 3 of the GNU Affero General Public License into a single
combined work, and to convey the resulting work.  The terms of this
License will continue to apply to the part which is the covered work,
but the special requirements of the GNU Affero General Public License,
section 13, concerning interaction through a network will apply to the
combination as such.

  14. Revised Versions of this License.

  The Free Software Foundation may publish revised and/or new versions of
the GNU General Public License from time to time.  Such new versions will
be similar in spirit to the present version, but may differ in detail to
address new problems or concerns.

  Each version is given a distinguishing version number.  If the
Program specifies that a certain numbered version of the GNU General
Public License "or any later version" applies to it, you have the
option of following the terms and conditions either of that numbered
version or of any later version published by the Free Software
Foundation.  If the Program does not specify a version number of the
GNU General Public License, you may choose any version ever published
by the Free Software Foundation.

  If the Program specifies that a proxy can decide which future
versions of the GNU General Public License can be used, that proxy's
public statement of acceptance of a version permanently authorizes you
to choose that version for the Program.

  Later license versions may give you additional or different
permissions.  However, no additional obligations are imposed on any
author or copyright holder as a result of your choosing to follow a
later version.

  15. Disclaimer of Warranty.

  THERE IS NO WARRANTY FOR THE PROGRAM, TO THE EXTENT PERMITTED BY
APPLICABLE LAW.  EXCEPT WHEN OTHERWISE STATED IN WRITING THE COPYRIGHT
HOLDERS AND/OR OTHER PARTIES PROVIDE THE PROGRAM "AS IS" WITHOUT WARRANTY
OF ANY KIND, EITHER EXPRESSED OR IMPLIED, INCLUDING, BUT NOT LIMITED TO,
THE IMPLIED WARRANTIES OF MERCHANTABILITY AND FITNESS FOR A PARTICULAR
PURPOSE.  THE ENTIRE RISK AS TO THE QUALITY AND PERFORMANCE OF THE PROGRAM
IS WITH YOU.  SHOULD THE PROGRAM PROVE DEFECTIVE, YOU ASSUME THE COST OF
ALL NECESSARY SERVICING, REPAIR OR CORRECTION.

  16. Limitation of Liability.

  IN NO EVENT UNLESS REQUIRED BY APPLICABLE LAW OR AGREED TO IN WRITING
WILL ANY COPYRIGHT HOLDER, OR ANY OTHER PARTY WHO MODIFIES AND/OR CONVEYS
THE PROGRAM AS PERMITTED ABOVE, BE LIABLE TO YOU FOR DAMAGES, INCLUDING ANY
GENERAL, SPECIAL, INCIDENTAL OR CONSEQUENTIAL DAMAGES ARISING OUT OF THE
USE OR INABILITY TO USE THE PROGRAM (INCLUDING BUT NOT LIMITED TO LOSS OF
DATA OR DATA BEING RENDERED INACCURATE OR LOSSES SUSTAINED BY YOU OR THIRD
PARTIES OR A FAILURE OF THE PROGRAM TO OPERATE WITH ANY OTHER PROGRAMS),
EVEN IF SUCH HOLDER OR OTHER PARTY HAS BEEN ADVISED OF THE POSSIBILITY OF
SUCH DAMAGES.

  17. Interpretation of Sections 15 and 16.

  If the disclaimer of warranty and limitation of liability provided
above cannot be given local legal effect according to their terms,
reviewing courts shall apply local law that most closely approximates
an absolute waiver of all civil liability in connection with the
Program, unless a warranty or assumption of liability accompanies a
copy of the Program in return for a fee.

                     END OF TERMS AND CONDITIONS

            How to Apply These Terms to Your New Programs

  If you develop a new program, and you want it to be of the greatest
possible use to the public, the best way to achieve this is to make it
free software which everyone can redistribute and change under these terms.

  To do so, attach the following notices to the program.  It is safest
to attach them to the start of each source file to most effectively
state the exclusion of warranty; and each file should have at least
the "copyright" line and a pointer to where the full notice is found.

    <one line to give the program's name and a brief idea of what it does.>
    Copyright (C) <year>  <name of author>

    This program is free software: you can redistribute it and/or modify
    it under the terms of the GNU General Public License as published by
    the Free Software Foundation, either version 3 of the License, or
    (at your option) any later version.

    This program is distributed in the hope that it will be useful,
    but WITHOUT ANY WARRANTY; without even the implied warranty of
    MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
    GNU General Public License for more details.

    You should have received a copy of the GNU General Public License
    along with this program.  If not, see <https://www.gnu.org/licenses/>.

Also add information on how to contact you by electronic and paper mail.

  If the program does terminal interaction, make it output a short
notice like this when it starts in an interactive mode:

    <program>  Copyright (C) <year>  <name of author>
    This program comes with ABSOLUTELY NO WARRANTY; for details type `show w'.
    This is free software, and you are welcome to redistribute it
    under certain conditions; type `show c' for details.

The hypothetical commands `show w' and `show c' should show the appropriate
parts of the General Public License.  Of course, your program's commands
might be different; for a GUI interface, you would use an "about box".

  You should also get your employer (if you work as a programmer) or school,
if any, to sign a "copyright disclaimer" for the program, if necessary.
For more information on this, and how to apply and follow the GNU GPL, see
<https://www.gnu.org/licenses/>.

  The GNU General Public License does not permit incorporating your program
into proprietary programs.  If your program is a subroutine library, you
may consider it more useful to permit linking proprietary applications with
the library.  If this is what you want to do, use the GNU Lesser General
Public License instead of this License.  But first, please read
<https://www.gnu.org/licenses/why-not-lgpl.html>.
"""
LGPL_LICENSE = """                   GNU LESSER GENERAL PUBLIC LICENSE
                       Version 3, 29 June 2007

 Copyright (C) 2007 Free Software Foundation, Inc. <https://fsf.org/>
 Everyone is permitted to copy and distribute verbatim copies
 of this license document, but changing it is not allowed.


  This version of the GNU Lesser General Public License incorporates
the terms and conditions of version 3 of the GNU General Public
License, supplemented by the additional permissions listed below.

  0. Additional Definitions.

  As used herein, "this License" refers to version 3 of the GNU Lesser
General Public License, and the "GNU GPL" refers to version 3 of the GNU
General Public License.

  "The Library" refers to a covered work governed by this License,
other than an Application or a Combined Work as defined below.

  An "Application" is any work that makes use of an interface provided
by the Library, but which is not otherwise based on the Library.
Defining a subclass of a class defined by the Library is deemed a mode
of using an interface provided by the Library.

  A "Combined Work" is a work produced by combining or linking an
Application with the Library.  The particular version of the Library
with which the Combined Work was made is also called the "Linked
Version".

  The "Minimal Corresponding Source" for a Combined Work means the
Corresponding Source for the Combined Work, excluding any source code
for portions of the Combined Work that, considered in isolation, are
based on the Application, and not on the Linked Version.

  The "Corresponding Application Code" for a Combined Work means the
object code and/or source code for the Application, including any data
and utility programs needed for reproducing the Combined Work from the
Application, but excluding the System Libraries of the Combined Work.

  1. Exception to Section 3 of the GNU GPL.

  You may convey a covered work under sections 3 and 4 of this License
without being bound by section 3 of the GNU GPL.

  2. Conveying Modified Versions.

  If you modify a copy of the Library, and, in your modifications, a
facility refers to a function or data to be supplied by an Application
that uses the facility (other than as an argument passed when the
facility is invoked), then you may convey a copy of the modified
version:

   a) under this License, provided that you make a good faith effort to
   ensure that, in the event an Application does not supply the
   function or data, the facility still operates, and performs
   whatever part of its purpose remains meaningful, or

   b) under the GNU GPL, with none of the additional permissions of
   this License applicable to that copy.

  3. Object Code Incorporating Material from Library Header Files.

  The object code form of an Application may incorporate material from
a header file that is part of the Library.  You may convey such object
code under terms of your choice, provided that, if the incorporated
material is not limited to numerical parameters, data structure
layouts and accessors, or small macros, inline functions and templates
(ten or fewer lines in length), you do both of the following:

   a) Give prominent notice with each copy of the object code that the
   Library is used in it and that the Library and its use are
   covered by this License.

   b) Accompany the object code with a copy of the GNU GPL and this license
   document.

  4. Combined Works.

  You may convey a Combined Work under terms of your choice that,
taken together, effectively do not restrict modification of the
portions of the Library contained in the Combined Work and reverse
engineering for debugging such modifications, if you also do each of
the following:

   a) Give prominent notice with each copy of the Combined Work that
   the Library is used in it and that the Library and its use are
   covered by this License.

   b) Accompany the Combined Work with a copy of the GNU GPL and this license
   document.

   c) For a Combined Work that displays copyright notices during
   execution, include the copyright notice for the Library among
   these notices, as well as a reference directing the user to the
   copies of the GNU GPL and this license document.

   d) Do one of the following:

       0) Convey the Minimal Corresponding Source under the terms of this
       License, and the Corresponding Application Code in a form
       suitable for, and under terms that permit, the user to
       recombine or relink the Application with a modified version of
       the Linked Version to produce a modified Combined Work, in the
       manner specified by section 6 of the GNU GPL for conveying
       Corresponding Source.

       1) Use a suitable shared library mechanism for linking with the
       Library.  A suitable mechanism is one that (a) uses at run time
       a copy of the Library already present on the user's computer
       system, and (b) will operate properly with a modified version
       of the Library that is interface-compatible with the Linked
       Version.

   e) Provide Installation Information, but only if you would otherwise
   be required to provide such information under section 6 of the
   GNU GPL, and only to the extent that such information is
   necessary to install and execute a modified version of the
   Combined Work produced by recombining or relinking the
   Application with a modified version of the Linked Version. (If
   you use option 4d0, the Installation Information must accompany
   the Minimal Corresponding Source and Corresponding Application
   Code. If you use option 4d1, you must provide the Installation
   Information in the manner specified by section 6 of the GNU GPL
   for conveying Corresponding Source.)

  5. Combined Libraries.

  You may place library facilities that are a work based on the
Library side by side in a single library together with other library
facilities that are not Applications and are not covered by this
License, and convey such a combined library under terms of your
choice, if you do both of the following:

   a) Accompany the combined library with a copy of the same work based
   on the Library, uncombined with any other library facilities,
   conveyed under the terms of this License.

   b) Give prominent notice with the combined library that part of it
   is a work based on the Library, and explaining where to find the
   accompanying uncombined form of the same work.

  6. Revised Versions of the GNU Lesser General Public License.

  The Free Software Foundation may publish revised and/or new versions
of the GNU Lesser General Public License from time to time. Such new
versions will be similar in spirit to the present version, but may
differ in detail to address new problems or concerns.

  Each version is given a distinguishing version number. If the
Library as you received it specifies that a certain numbered version
of the GNU Lesser General Public License "or any later version"
applies to it, you have the option of following the terms and
conditions either of that published version or of any later version
published by the Free Software Foundation. If the Library as you
received it does not specify a version number of the GNU Lesser
General Public License, you may choose any version of the GNU Lesser
General Public License ever published by the Free Software Foundation.

  If the Library as you received it specifies that a proxy can decide
whether future versions of the GNU Lesser General Public License shall
apply, that proxy's public statement of acceptance of any version is
permanent authorization for you to choose that version for the
Library.
"""

try:
    from embedded_licenses import BUILD_VERSIONS, BUILD_NOTICES, MISSING_NOTICES
except ImportError:
    BUILD_VERSIONS, BUILD_NOTICES, MISSING_NOTICES = {}, {}, []


def license_sections():
    """Use actual installed package metadata; use collected notices in frozen builds."""
    from importlib import metadata
    overview = [APP_NAME + " v" + APP_VERSION, "Project license: BSD-3-Clause", "Project: " + PROJECT_URL,
        "Uses pyte (GNU LGPL v3) and wcwidth (MIT). Python and Tcl/Tk have their own licenses.",
        "PyInstaller is an optional build tool; its bundling exception does not replace dependency licenses.",
        "Original source, notices and instructions for rebuilding with a modified pyte: " + PROJECT_URL,
        "A public binary release must also provide the exact corresponding source and other required materials. See THIRD_PARTY_NOTICES.md."]
    if BUILD_VERSIONS:
        overview.append("Build versions: " + ", ".join(f"{name} {ver}" for name, ver in BUILD_VERSIONS.items()))
    if MISSING_NOTICES:
        overview.append("INCOMPLETE BUILD NOTICES: " + "; ".join(MISSING_NOTICES))
    if not BUILD_NOTICES:
        overview.append("Source run or build without collected notices. Some native runtime notices may be absent. Run prepare_licenses.py before building a release.")
    sections = {"Overview": "\n\n".join(overview), "Project — BSD-3-Clause": PROJECT_LICENSE,
                "GNU LGPL v3 (pyte)": LGPL_LICENSE, "GNU GPL v3": GPL_LICENSE}
    sections.update(BUILD_NOTICES)
    if not BUILD_NOTICES:
        for name in ("pyte", "wcwidth"):
            try:
                dist = metadata.distribution(name)
                for f in dist.files or []:
                    if any(w in f.name.lower() for w in ("license", "licence", "copying", "copyright", "authors", "notice")):
                        path = dist.locate_file(f)
                        if path.is_file():
                            sections[f"{name} {dist.version} / {f}"] = path.read_text(encoding="utf-8", errors="replace")
            except (metadata.PackageNotFoundError, OSError):
                pass
    return sections


def available_cpus():
    try:
        return max(1,len(os.sched_getaffinity(0)))
    except (AttributeError,OSError):
        count=getattr(os,'process_cpu_count',os.cpu_count)()
        return max(1,count or 1)


def default_workers():
    return min(64,max(1,available_cpus()-1))


def validated_int(value,label,low,high):
    try: number=int(value)
    except (ValueError,TypeError): raise ValueError(f'{label}: enter an integer from {low} to {high}.') from None
    if not low<=number<=high:raise ValueError(f'{label}: enter an integer from {low} to {high}.')
    return number


def worker_count(value):
    return default_workers() if str(value).strip().lower()=='auto' else validated_int(value,'Parallel workers',0,64)


def format_rate(rate):
    if rate>=1048576:return f'{rate/1048576:.2f} MiB/s'
    if rate>=1024:return f'{rate/1024:.1f} KiB/s'
    return f'{rate:.0f} B/s'


def timeline_state(app,offset):
    """Classify by actual readable coverage, not worker progress alone."""
    def contains(start,end):return start<=offset<end or offset==app.total==end
    if app.frames and app.positions[0]<=offset<=app.scanned:return 'Ready foreground cache'
    for a,b in getattr(app,'parallel_ready',{}):
        if contains(a,b):return 'Verified ready segment'
    for job in getattr(app,'parallel_failed',set()):
        if contains(*job):
            return 'Failed segment / retry pending' if job in getattr(app,'parallel_retry_due',{}) else 'Failed segment / manual retry required'
    for job in getattr(app,'parallel_running',{}):
        a,b=job
        if contains(a,b):
            report=getattr(app,'parallel_progress',{}).get(job,{})
            stop=min(b,max(a,report.get('offset',a)))
            state='Retrying' if job in getattr(app,'parallel_retry_counts',{}) else 'Rendering'
            return f'{state}: {(stop-a)/max(1,b-a):.1%} of segment | ' + ('Reported progress, not yet readable' if offset<=stop and stop>a else 'Awaiting render')
    for a,b in getattr(app,'parallel_jobs',[]):
        if contains(a,b):return 'Queued for background rendering'
    return 'Not rendered yet'


class TimelineCanvas(tk.Canvas):
    """One byte-addressed track: set() moves the thumb without triggering a seek."""
    def __init__(self,parent,app):
        super().__init__(parent,height=45,bg='#e5e5e5',highlightthickness=0,takefocus=True)
        self.app=app; self.offset=0; self.drag_offset=None

    def set(self,offset):
        self.offset=max(0,min(self.app.total,int(offset)))
        self.paint_playhead()

    def get(self):
        return self.offset if self.drag_offset is None else self.drag_offset

    def paint_playhead(self):
        self.delete('playhead')
        if not self.app.path or not self.app.total:return
        x=8+max(1,self.winfo_width()-16)*min(1,max(0,self.get()/self.app.total))
        # Narrow contrasting stroke plus an open thumb outline keeps coverage visible.
        self.create_line(x,17,x,31,fill='white',width=4,tags='playhead')
        self.create_line(x,17,x,31,fill='#20252a',width=2,tags='playhead')
        self.create_polygon(x-5,16,x+5,16,x,21,fill='#20252a',outline='white',tags='playhead')
        self.tag_raise('playhead')


class App:
    def __init__(self, root):
        self.root = root; root.title('Terminal Log Replayer v30'); root.geometry('1100x750')
        DATA_DIR.mkdir(exist_ok=True, mode=0o700)
        self.settings_path=str(DATA_DIR/'settings.json'); self.path=None
        legacy=Path.home()/'.putty-replay.json'
        if not Path(self.settings_path).exists() and legacy.is_file():
            shutil.copyfile(legacy,self.settings_path)
        try:
            with open(self.settings_path,encoding='utf-8') as f: self.settings=json.load(f)
        except (OSError,ValueError): self.settings={}
        self.settings.setdefault('files',{}); self.settings.setdefault('recent',[])
        self.frames = []; self.cache = None; self.source = None; self.eof = True; self.total = 0; self.scanned = 0; self.index = 0; self.playing = False; self.busy = False; self.q = queue.Queue(); self.cancel = threading.Event()
        style=ttk.Style(root)
        style.theme_use('clam')
        style.configure('.', font=(tkfont.nametofont('TkDefaultFont',root=root).actual('family'),10), background='#e5e5e5', foreground='#292929')
        style.configure('TButton', padding=(6,3), relief='raised')
        style.configure('Transport.TButton',padding=(3,0),relief='raised')
        style.map('TButton', background=[('active','#d5e0ed'),('pressed','#c2d1e2')])
        style.configure('Accent.TButton', background='#505c68', foreground='white')
        style.map('Accent.TButton', background=[('active','#244b83'),('pressed','#1c3c6b')])
        style.configure('TScale', background='#e5e5e5', troughcolor='#bcbcbc')
        root.configure(background='#e5e5e5')
        root.option_add('*Menu.font', (tkfont.nametofont('TkDefaultFont',root=root).actual('family'),10))
        self.auto_geometry=tk.BooleanVar(value=True); self.cols=tk.StringVar(value='237'); self.rows=tk.StringVar(value='64'); self.enc=tk.StringVar(value='utf-8')
        self.speed=tk.StringVar(value='100'); self.batch=tk.StringVar(value='32768'); self.graphics=tk.BooleanVar(value=True)
        self.fine_step=tk.StringVar(value='16'); self.anchor_folder=None; self.navigator=None; self.play_fraction=0.0; self.play_timer=None; self.fine_replay=None; self.fine_rows=None; self.fine_offset=None; self.search_summary=''; self.search_range=None
        self.query=tk.StringVar(); self.search_mode=tk.StringVar(value='raw'); self.search_regex=tk.BooleanVar(value=False); self.search_case=tk.BooleanVar(value=False); self.fast_proc=None; self.fast_folder=None; self.plain_folder=None; self.last_fast_hit=None; self.geometry_label=tk.StringVar(value='237 x 64')
        controls=ttk.Frame(root,padding=(10,8,10,3)); controls.pack(fill='x')
        self.icons={name:self.transport_icon(name) for name in ('rewind','prev','play','pause','next','forward','stop','info')}
        for name, action, hint in [('rewind',lambda:self.step_units(-int(self.fine_step.get())),'Step backward; Shift+click: 100 frames'),('prev',lambda:self.step_units(-1),'Previous stream unit; Shift+click: previous frame'),('play',self.toggle,'Play / pause'),('next',lambda:self.step_units(1),'Next stream unit; Shift+click: next frame'),('forward',lambda:self.step_units(int(self.fine_step.get())),'Step forward; Shift+click: 100 frames'),('stop',self.stop,'Stop / cancel analysis')]:
            btn=ttk.Button(controls,image=self.icons[name],command=action,style="Transport.TButton")
            if name in ("rewind","prev","next","forward"):
                delta={"rewind":-100,"prev":-1,"next":1,"forward":100}[name]
                btn.bind("<Shift-Button-1>",lambda e,n=delta:(self.jump(n),"break")[1])
                btn.bind("<Shift-ButtonRelease-1>",lambda e:"break")
            if name=='play': self.play_button=btn
            btn.pack(side='left',padx=2); self.bind_hint(btn,lambda h=hint:h)
        ttk.Label(controls,text='Units/s').pack(side='left',padx=(12,4)); ttk.Combobox(controls,textvariable=self.speed,values=['1','2','5','10','25','50','100','250','500','1000','5000','10000','50000'],width=5,state='readonly').pack(side='left')
        info=ttk.Button(controls,image=self.icons['info'],command=self.info_dialog,style='Transport.TButton'); info.pack(side='right'); self.bind_hint(info,self.info_text)
        self.pos=ttk.Label(controls,text='Frame: 0 / 0'); self.pos.pack(side='left',padx=12)
        self.background_label=tk.StringVar(value='Background: -'); bg=ttk.Label(controls,textvariable=self.background_label); bg.pack(side='right',padx=6); self.bind_hint(bg,self.info_text)
        # A single canvas combines the cache coverage, markers and seek thumb.
        self.marker_bar=TimelineCanvas(root,self); self.slider=self.marker_bar
        self.marker_bar.pack(fill='x',padx=12,pady=(0,4)); self.updating=False
        self.tip=None; self.marker_pending=None; self.timeline_press_x=None; self.timeline_drag=False; self.timeline_double=False
        self.marker_bar.bind('<Configure>',lambda e:self.draw_markers()); self.marker_bar.bind('<Motion>',self.marker_hover); self.marker_bar.bind('<Leave>',lambda e:self.hide_tip())
        self.marker_bar.bind('<Button-1>',self.marker_click); self.marker_bar.bind('<B1-Motion>',self.marker_drag); self.marker_bar.bind('<ButtonRelease-1>',self.marker_release)
        self.marker_bar.bind('<Double-Button-1>',self.marker_double); self.marker_bar.bind('<Button-3>',self.marker_menu)
        pane=ttk.Frame(root); pane.pack(fill='both',expand=True,padx=8); self.text=tk.Text(pane,wrap='none',font='TkFixedFont',background='#111827',foreground='#e5e7eb',insertbackground='white',undo=False,borderwidth=1,relief='solid',highlightthickness=0,padx=0,pady=0); self.text.pack(side='left',fill='both',expand=True); sy=ttk.Scrollbar(pane,orient='vertical',command=self.text.yview); sy.pack(side='right',fill='y'); self.text.configure(yscrollcommand=sy.set); sx=ttk.Scrollbar(root,orient='horizontal',command=self.text.xview); sx.pack(fill='x',padx=8); self.text.configure(xscrollcommand=sx.set,state='disabled'); self.tags={}; self.fonts={}; self.base_font=terminal_font(root,10); self.text.configure(font=self.base_font); self.font_size=10; self.font_preference=""; self.reset_view=True; self.resume_view=None; self.text.tag_configure('hit',background='#fbbf24',foreground='black'); self.text.configure(exportselection=False,selectbackground='#537da4',selectforeground='white',inactiveselectbackground='#537da4'); self.text.bind('<Control-c>',self.copy_selection); self.text.bind('<Control-a>',self.select_screen); self.text.bind('<Button-1>',self.selection_start,add='+')
        self.status=tk.StringVar(value='Open an All session output log. Set the original terminal size.'); root.after(80,self.poll)
        self.cache_label=tk.StringVar(value='Cache: 0 B');  self.theme=tk.StringVar(value='Dark'); self.contrast=tk.BooleanVar(value=True); self.checkpoints=tk.StringVar(value='5'); self.vim=tk.BooleanVar(value=False); self.preload=tk.BooleanVar(value=True); self.workers=tk.StringVar(value='Auto'); self.preload_paused=False; self.trim_copy=tk.BooleanVar(value=True)
        self.restore_preferences(); self.apply_theme()
        self.menu=tk.Menu(root); root.config(menu=self.menu)
        fm=tk.Menu(self.menu,tearoff=False); self.menu.add_cascade(label='File',menu=fm)
        fm.add_command(label='Open...',command=self.open,accelerator='Ctrl+O')
        self.recent_menu=tk.Menu(fm,tearoff=False); fm.add_cascade(label='Recent files',menu=self.recent_menu)
        fm.add_command(label='Exit',command=self.close)
        bm=tk.Menu(self.menu,tearoff=False); self.menu.add_cascade(label='Bookmarks',menu=bm)
        bm.add_command(label='Add bookmark...',command=self.add_bookmark,accelerator='Ctrl+B')
        bm.add_command(label='Manage bookmarks...',command=self.bookmarks)
        fm.insert_command(2,label='Save screen...',command=self.save,accelerator='Ctrl+S')
        fm.insert_command(3,label='Copy screen',command=self.copy)
        fm.insert_command(4,label='Copy selection',command=self.copy_selection,accelerator='Ctrl+C')
        sm=tk.Menu(self.menu,tearoff=False); self.menu.add_cascade(label='Search',menu=sm)
        sm.add_command(label='Find text...',command=self.find_dialog,accelerator='Ctrl+F')
        sm.add_command(label='Find next',command=lambda:self.search(1),accelerator='F3')
        sm.add_command(label='Find previous',command=lambda:self.search(-1),accelerator='Shift+F3')
        sm.add_command(label='Last search result',command=lambda:messagebox.showinfo('Search',self.search_summary or 'No search performed.',parent=self.root))
        vm=tk.Menu(self.menu,tearoff=False); self.menu.add_cascade(label='View',menu=vm)
        tm=tk.Menu(vm,tearoff=False); vm.add_cascade(label='Terminal theme',menu=tm)
        for name in THEMES: tm.add_radiobutton(label=name,variable=self.theme,value=name,command=self.apply_theme)
        vm.add_checkbutton(label='Contrast correction',variable=self.contrast,command=self.apply_theme)
        vm.add_command(label='Terminal font...',command=self.font_dialog)
        vm.add_command(label='Increase font size',command=lambda:self.zoom(1),accelerator='Ctrl++')
        vm.add_command(label='Decrease font size',command=lambda:self.zoom(-1),accelerator='Ctrl+-')
        vm.add_command(label='Reset scroll position',command=self.home_view)
        em=tk.Menu(self.menu,tearoff=False); self.menu.add_cascade(label='Settings',menu=em)
        em.add_command(label='Terminal and decoding...',command=self.terminal_dialog)
        em.add_command(label='Reload with new settings',command=self.reload,accelerator='Ctrl+R')
        em.add_checkbutton(label='Background analysis',variable=self.preload,command=self.toggle_background)
        em.add_command(label='Resume analysis / retry failures',command=self.resume_background)
        em.add_command(label='Retry failed segments',command=self.retry_background)
        em.add_command(label='Pause background analysis',command=self.pause_background)
        em.add_command(label='Delete checkpoints',command=self.clear_checkpoints)
        em.add_command(label='Manage cache...',command=self.manage_cache)
        fm.add_command(label='Clear recent files',command=lambda:self.clear_history(False))
        fm.add_command(label='Remove missing files from history',command=lambda:self.clear_history(True))
        hm=tk.Menu(self.menu,tearoff=False); self.menu.add_cascade(label='Help',menu=hm)
        hm.add_command(label='About...',command=self.about_dialog)
        hm.add_command(label='Licenses...',command=self.licenses_dialog)
        hm.add_command(label='Timeline legend...',command=self.timeline_legend)
        root.bind('<Control-f>',lambda e:self.find_dialog()); root.bind('<F3>',lambda e:self.search(1)); root.bind('<Shift-F3>',lambda e:self.search(-1)); root.bind('<Control-s>',lambda e:self.save()); root.bind('<Control-plus>',lambda e:self.zoom(1)); root.bind('<Control-equal>',lambda e:self.zoom(1)); root.bind('<Control-minus>',lambda e:self.zoom(-1))
        root.bind('<Control-r>',lambda e:self.reload()); root.bind('<Control-o>',lambda e:self.open()); root.bind('<Control-b>',lambda e:self.add_bookmark())
        for key,delta in [('Left',-1),('Up',-1),('Right',1),('Down',1),('Prior',-100),('Next',100)]:
            handler=self.key_jump if abs(delta)==100 else self.key_unit
            root.bind('<'+key+'>',lambda e,n=delta,h=handler:h(e,n)); self.text.bind('<'+key+'>',lambda e,n=delta,h=handler:h(e,n)); self.slider.bind('<'+key+'>',lambda e,n=delta,h=handler:h(e,n))
            if abs(delta)==1:
                root.bind('<Control-'+key+'>',lambda e,n=delta:self.key_jump(e,n)); self.text.bind('<Control-'+key+'>',lambda e,n=delta:self.key_jump(e,n))
        for key,delta in [('Left',-1),('Up',-1),('Right',1),('Down',1)]:
            root.bind('<Shift-'+key+'>',lambda e,n=delta:self.key_fine(e,n)); self.text.bind('<Shift-'+key+'>',lambda e,n=delta:self.key_fine(e,n)); self.slider.bind('<Shift-'+key+'>',lambda e,n=delta:self.key_fine(e,n))
        root.protocol('WM_DELETE_WINDOW',self.close); self.refresh_recent()
        root.after(10000,self.autosave)
        root.after(100,self.preload_tick)
    def transport_icon(self,name):
        image=tk.PhotoImage(width=24,height=18)
        ink='#303030'
        def rect(x,y,w,h): image.put(ink,to=(x,y,x+w,y+h))
        def triangle(x,d,w=9):
            for i in range(w):
                height=max(1,14-i*14//w); xx=x+i if d==1 else x+w-1-i
                rect(xx,9-height//2,1,height)
        if name=='play':triangle(7,1,11)
        elif name=='pause':rect(6,3,4,12);rect(14,3,4,12)
        elif name=='stop':rect(6,3,12,12)
        elif name=='prev':rect(4,2,2,14);triangle(8,-1,10)
        elif name=='next':triangle(6,1,10);rect(18,2,2,14)
        elif name=='rewind':triangle(3,-1);triangle(12,-1)
        elif name=='forward':triangle(3,1);triangle(12,1)
        elif name=='info':
            for y in range(1,17):
                for x in range(4,20):
                    if 42 <= (x-11.5)**2+(y-8.5)**2 <= 64: rect(x,y,1,1)
            rect(11,4,2,2); rect(11,8,2,5)
        return image
    def preload_tick(self):
        try:
            self.parallel_tick()
            parallel=worker_count(self.workers.get())>0 and not getattr(self,'index_error','')
            if self.preload.get() and not self.preload_paused and not parallel and (not self.busy or getattr(self,'job',(None,))[0] in ('fine','fast-search')) and self.source and not self.eof:
                deadline=time.monotonic()+0.018
                while not self.eof and time.monotonic()<deadline:self.advance()
                self.update_frame_counter()
                if not self.busy:self.status.set(f'Sequential analysis (current segment): {self.scanned/max(1,self.total):.1%}' if not self.eof else 'Analysis complete.')
        except Exception as e:
            self.preload_paused=True; self.parallel_error=str(e); self.status.set('Background analysis: '+str(e))
        finally:self.root.after(50,self.preload_tick)

    def parallel_reset(self,keep_active=False):
        self.parallel_pause()
        if getattr(self,'cache_shared',False):
            if keep_active:self.ensure_writable_cache()
            else:self.cache.close(); self.cache=None; self.cache_shared=False
        folder=getattr(self,'parallel_folder',None)
        if folder:shutil.rmtree(folder,ignore_errors=True)
        self.parallel_folder=None; self.parallel_jobs=[]; self.parallel_ready={}; self.parallel_running={}; self.parallel_failed=set(); self.parallel_error=''; self.parallel_cache_bytes=0; self.last_cache_measure=-100
        self.index_proc=None; self.index_done=False; self.index_error=''; self.index_progress={}; self.parallel_progress={}; self.last_parallel_poll=-100; self.index_started=0; self.worker_started={}; self.parallel_bases={}; self.parallel_failure_details={}; self.parallel_retry_counts={}; self.parallel_retry_due={}

    def parallel_pause(self):
        running=getattr(self,'parallel_running',{})
        processes=list(running.values())
        index=getattr(self,'index_proc',None)
        if index is not None:processes.append(index)
        for proc in processes:
            if proc.poll() is None:proc.terminate()
        for proc in processes:
            if proc.poll() is None:
                try:proc.wait(timeout=.25)
                except subprocess.TimeoutExpired:proc.kill(); proc.wait()
        # Pausing a retry is not another failure and must not consume its budget.
        for job in running:
            if job in getattr(self,'parallel_retry_counts',{}):
                self.parallel_failed.add(job); self.parallel_retry_due[job]=time.monotonic()
        running.clear(); self.index_proc=None; self.parallel_progress={}; self.worker_started={}

    def parallel_plan(self):
        if not self.path or not self.total or not self.preload.get() or self.preload_paused or not worker_count(self.workers.get()):return
        if self.parallel_folder is None:
            self.parallel_folder=Path(tempfile.mkdtemp(prefix='parallel-',dir=DATA_DIR))
        self.checkpoint_offsets=sorted(int(p.stem) for p in self.cp_dir.glob('*.cp') if p.stem.isdigit()) if self.cp_pct else []
        self.parallel_jobs=plan_segments(self.total,self.checkpoint_offsets,self.index_done or not self.cp_pct,
                                        (*self.parallel_running,*self.parallel_ready,*self.parallel_failed))

    def parallel_tick(self):
        if not getattr(self,'path',None) or not self.total:return
        if not self.preload.get() or self.preload_paused or not worker_count(self.workers.get()):
            if getattr(self,'parallel_running',{}) or getattr(self,'index_proc',None) is not None:self.parallel_pause()
            return
        now=time.monotonic()
        if now-getattr(self,'last_parallel_poll',-100)<.20:return
        self.last_parallel_poll=now
        if not self.parallel_folder:self.parallel_plan()
        if not self.parallel_folder:return
        # First-pass indexer is a separate process. It saves only full checkpoints
        # and counts frames; it does not compress/store images or temporary anchors.
        indexbase=self.parallel_folder/'index'
        progress=indexbase.with_suffix('.progress.json')
        if self.index_proc is not None:
            report=read_progress(progress)
            if report:self.index_progress=report
            rc=self.index_proc.poll()
            if rc is not None:
                self.index_proc=None
                report=read_progress(progress) or self.index_progress
                if rc==0 and report.get('done'):
                    self.index_done=True; self.index_progress=report
                else:
                    try:detail=indexbase.with_suffix('.err').read_text(encoding='utf-8',errors='replace')[-1000:]
                    except OSError:detail=''
                    self.index_error=report.get('error') or detail or f'Indexer exit {rc}'
        if self.cp_pct and not self.index_done and not self.index_error and self.index_proc is None:
            # Resume the first pass at the last available checkpoint, not at zero.
            args={'path':self.path,'signature':self.signature,'params':self.active_params,'cp_dir':str(self.cp_dir),'total':self.total,'base':str(indexbase),'cp_pct':self.cp_pct,'cp_step':self.cp_step}
            try:
                progress.unlink(missing_ok=True); self.index_progress={}; self.index_started=now
                with indexbase.with_suffix('.err').open('wb') as err:
                    self.index_proc=subprocess.Popen(worker_command('--index-worker',args),stdout=subprocess.DEVNULL,stderr=err)
            except OSError as e:self.index_error=str(e)
        # Each worker attempt has its own output files. This prevents a stale
        # one-file Windows child from overwriting the results of a restarted job.
        if not hasattr(self,'parallel_bases'):self.parallel_bases={}
        if not hasattr(self,'parallel_failure_details'):self.parallel_failure_details={}
        # Discover checkpoint files written by the indexer on every poll.
        for job,proc in list(self.parallel_running.items()):
            base=self.parallel_bases.get(job,self.parallel_folder/str(job[0])); report=read_progress(base.with_suffix('.progress.json'))
            if report:self.parallel_progress[job]=report
            rc=proc.poll()
            if rc is None:continue
            del self.parallel_running[job]; self.worker_started.pop(job,None); self.parallel_progress.pop(job,None)
            try:
                if rc:raise ValueError(f'worker exit {rc}')
                meta=json.loads(base.with_suffix('.json').read_text(encoding='utf-8')); cache=base.with_suffix('.bin')
                with cache.open('rb') as f:file_size=f.seek(0,2)
                validate_segment_meta(meta,job,file_size)
                if job[1]<self.total and not base.with_suffix('.end').is_file():raise ValueError('Missing end state')
                self.parallel_ready[job]=(meta,cache,file_size)
                self.parallel_failure_details.pop(job,None)
                getattr(self,'parallel_retry_counts',{}).pop(job,None)
                getattr(self,'parallel_retry_due',{}).pop(job,None)
                if not self.parallel_failure_details and not self.parallel_failed:self.parallel_error=''
                if self.frames:self.update_frame_counter()
            except (OSError,ValueError,KeyError) as e:
                schedule_segment_retry(self,job,now)
                try:detail=base.with_suffix('.err').read_text(encoding='utf-8',errors='replace')[-800:]
                except OSError:detail=''
                self.parallel_error=f'{job[0]}-{job[1]} B: {e}'+((' | '+((report or {}).get('error') or detail)) if (report or {}).get('error') or detail else '')
                self.parallel_failure_details[job]=self.parallel_error
                # The rejection occurs in the parent, not the worker. Keep the
                # diagnostic separate from stderr, and never write log contents.
                try:base.with_suffix('.parent.err').write_text(self.parallel_error+'\n',encoding='utf-8')
                except OSError:pass
            self.last_cache_measure=-100
        self.parallel_plan()
        # The configured limit includes the indexer. A 2-process configuration
        # can index and render simultaneously; after indexing, both render.
        slots=max(0,worker_count(self.workers.get())-len(self.parallel_running)-int(self.index_proc is not None))
        # Retry the exact failed range, even if a new checkpoint now splits it.
        retries=[j for j,t in getattr(self,'parallel_retry_due',{}).items()
                 if t<=now and j in self.parallel_failed]
        pending=list(self.parallel_jobs)+retries
        here=self.visible_offset() if self.frames else 0
        pending.sort(key=lambda j: (j not in retries, 0 if j[0]<=here<j[1] else min(abs(here-j[0]),abs(here-j[1]))))
        for job in pending[:slots]:
            self.parallel_failed.discard(job); getattr(self,'parallel_retry_due',{}).pop(job,None)
            base=self.parallel_folder/f'{job[0]}-{job[1]}-{time.time_ns()}'
            self.parallel_bases[job]=base
            args={'path':self.path,'signature':self.signature,'params':self.active_params,'cp_dir':str(self.cp_dir),'start':job[0],'end':job[1],'total':self.total,'base':str(base),'anchor_folder':str(self.anchor_folder) if self.anchor_folder else None,'cp_pct':0,'cp_step':self.cp_step}
            try:
                with base.with_suffix('.err').open('wb') as err:
                    self.parallel_running[job]=subprocess.Popen(worker_command('--segment-worker',args),stdout=subprocess.DEVNULL,stderr=err)
                self.worker_started[job]=now
            except OSError as e:
                self.parallel_error=f'{job[0]}-{job[1]} B: {e}'; self.parallel_failure_details[job]=self.parallel_error
                schedule_segment_retry(self,job,now)
        self.draw_markers()

    def ensure_writable_cache(self):
        if not getattr(self,'cache_shared',False):return
        newcache=tempfile.TemporaryFile(dir=DATA_DIR)
        try:
            self.cache.seek(0); shutil.copyfileobj(self.cache,newcache)
        except Exception:
            newcache.close(); raise
        self.cache.close(); self.cache=newcache; self.cache_shared=False

    def prepare_ready(self,job):
        meta,cache,_=self.parallel_ready[job]; end=job[1]; restored=None
        if end<self.total:
            restored=read_checkpoint(cache.with_suffix('.end'))
            if restored[3]!=meta['base']+len(meta['frames'])-1:raise ValueError('Checkpoint frame mismatch')
        c,r=int(self.active_params['cols']),int(self.active_params['rows'])
        screen=Terminal(c,r); decoder=codecs.getincrementaldecoder(self.active_params['enc'])(errors='replace')
        if restored:
            screen.__dict__.update(thaw_state(restored[0],c,r)); decoder.setstate(restored[1])
        stream=pyte.Stream(screen); stream.use_utf8=restored[2] if restored else not self.active_params['graphics']
        return screen,decoder,stream

    def finish_ready(self,job,terminal):
        end=job[1]; self.screen,self.decoder,self.stream=terminal
        self.filter=Filter(); self.source.seek(end); self.anchor_slot=end//ANCHOR_STRIDE-1; self.tokens=self.token_stream(); self.scanned=end; self.eof=end==self.total; self.cp_next=end//self.cp_step+1; self.last_vim_frame=end
        self.lines_cache=[row_data(self.screen.buffer[y],self.screen.columns) for y in range(self.screen.lines)]; self.prev=list(self.lines_cache); self.first_render=True

    def activate_ready(self,target):
        choices=[j for j in getattr(self,'parallel_ready',{}) if j[0]<=target<=j[1]]
        if not choices:return False
        job=max(choices); meta,cache,_=self.parallel_ready[job]
        # Open cached data read-only. No whole-segment copy on timeline jumps.
        try:
            terminal=self.prepare_ready(job)
            newcache=cache.open('rb')
        except Exception as e:
            self.parallel_ready.pop(job,None)
            self.parallel_error=f'{job[0]}-{job[1]} B: {e}'
            if not hasattr(self,'parallel_failure_details'):self.parallel_failure_details={}
            self.parallel_failure_details[job]=self.parallel_error
            schedule_segment_retry(self,job,time.monotonic()); self.draw_markers(); return False
        self.cache.close(); self.cache=newcache; self.cache_shared=True; self.frames=list(meta['frames']); self.positions=[f[0] for f in self.frames]; self.frame_base=meta['base']; self.index=0
        self.finish_ready(job,terminal)
        return True

    def extend_ready(self):
        # If playback reaches the end of one range, reuse a completed next range.
        # The first snapshot of each range is the checkpoint itself, not a new frame.
        choices=[j for j in getattr(self,'parallel_ready',{}) if j[0]==self.scanned]
        if not choices:return False
        job=max(choices); meta,cache,_=self.parallel_ready[job]
        if meta['base']!=self.frame_base+len(self.frames)-1:return False
        try:
            terminal=self.prepare_ready(job)
            with cache.open('rb') as f:
                _,off,size=meta['frames'][0]; f.seek(off)
                if json.loads(zlib.decompress(f.read(size)))!=self.styled_frame(len(self.frames)-1):return False
                self.ensure_writable_cache(); self.cache.seek(0,2); base=self.cache.tell(); f.seek(0); shutil.copyfileobj(f,self.cache)
        except Exception:return False
        self.frames.extend((pos,base+off,size) for pos,off,size in meta['frames'][1:]); self.positions.extend(f[0] for f in meta['frames'][1:]); self.finish_ready(job,terminal)
        return True

    def selection_start(self,event):
        self.playing=False
        if self.busy:
            self.cancel.set()
    def select_screen(self,event=None):
        self.playing=False
        self.text.tag_add('sel','1.0','end-1c')
        return 'break'
    def copy_selection(self,event=None):
        ranges=self.text.tag_ranges('sel')
        if ranges:
            value=self.text.get(ranges[0],ranges[1])
            self.copy_text(value)
        return 'break'
    def bind_hint(self,widget,provider):
        widget.bind('<Enter>',lambda e:self.show_hint(e,provider()))
        widget.bind('<Leave>',lambda e:self.hide_tip())
    def show_hint(self,event,value):
        self.hide_tip(); self.tip=tk.Toplevel(self.root); self.tip.wm_overrideredirect(True)
        label=tk.Label(self.tip,text=value,justify='left',background='#ffffdc',foreground='#222222',relief='solid',borderwidth=1,padx=8,pady=5); label.pack(); self.tip.update_idletasks()
        x=max(0,min(event.x_root+8,self.root.winfo_screenwidth()-self.tip.winfo_reqwidth()-8)); self.tip.geometry(f'+{x}+{event.y_root+20}')
    def about_dialog(self):
        import webbrowser
        win=tk.Toplevel(self.root); win.title('About '+APP_NAME); win.transient(self.root)
        win.resizable(False,False)
        body=ttk.Frame(win,padding=18); body.pack(fill='both',expand=True)
        ttk.Label(body,text=APP_NAME, font=('TkDefaultFont',16,'bold')).pack(anchor='w')
        ttk.Label(body,text='Version '+APP_VERSION+'  |  BSD-3-Clause').pack(anchor='w',pady=(3,12))
        ttk.Label(body,text='Replay PuTTY terminal logs recorded with All session output.\nInspect and recover visible text locally.',justify='left').pack(anchor='w')
        ttk.Label(body,text='Project initiator and tester: '+PROJECT_AUTHOR+'\nVibe-coded through iterative collaboration with ChatGPT.',justify='left').pack(anchor='w',pady=12)
        ttk.Label(body,text='Independent project; not affiliated with PuTTY.\nUses pyte (LGPL v3) and wcwidth (MIT).',justify='left').pack(anchor='w')
        link=ttk.Label(body,text=PROJECT_URL,foreground='#1d5ca4',cursor='hand2'); link.pack(anchor='w',pady=12)
        link.bind('<Button-1>',lambda e:webbrowser.open(PROJECT_URL))
        buttons=ttk.Frame(body); buttons.pack(fill='x')
        ttk.Button(buttons,text='Copy repository URL',command=lambda:self.copy_text(PROJECT_URL)).pack(side='left')
        ttk.Button(buttons,text='Licenses...',command=self.licenses_dialog).pack(side='left',padx=6)
        ttk.Button(buttons,text='Close',command=win.destroy).pack(side='right')
        win.bind('<Escape>',lambda e:win.destroy())

    def licenses_dialog(self):
        win=tk.Toplevel(self.root); win.title('Licenses and third-party notices'); win.geometry('850x580'); win.transient(self.root)
        body=ttk.Frame(win,padding=10); body.pack(fill='both',expand=True)
        sections=license_sections(); choice=tk.StringVar(value='Overview')
        selector=ttk.Combobox(body,textvariable=choice,values=list(sections),state='readonly'); selector.pack(fill='x',pady=(0,8))
        pane=ttk.Frame(body); pane.pack(fill='both',expand=True)
        text=tk.Text(pane,wrap='word',font='TkFixedFont',padx=8,pady=8,undo=False)
        sb=ttk.Scrollbar(pane,orient='vertical',command=text.yview); sb.pack(side='right',fill='y'); text.pack(side='left',fill='both',expand=True); text.configure(yscrollcommand=sb.set)
        def show(event=None):
            text.configure(state='normal'); text.delete('1.0','end'); text.insert('1.0',sections[choice.get()]); text.configure(state='disabled'); text.yview_moveto(0)
        selector.bind('<<ComboboxSelected>>',show); show()
        buttons=ttk.Frame(body); buttons.pack(fill='x',pady=(8,0))
        ttk.Button(buttons,text='Copy notice',command=lambda:self.copy_text(sections[choice.get()])).pack(side='left')
        ttk.Button(buttons,text='Close',command=win.destroy).pack(side='right')
        win.bind('<Escape>',lambda e:win.destroy())

    def info_text(self):
        self.update_cache_label()
        position='No log open' if not self.frames else f'Position: {self.visible_offset()/max(1,self.total):.2%} ({self.visible_offset():,} B) | segment from {self.positions[0]/max(1,self.total):.2%}'
        extra=''
        if getattr(self,'parallel_folder',None):
            extra='\n'+self.background_details()
            if getattr(self,'parallel_error',''):extra+='\nLast worker error: '+self.parallel_error
            if getattr(self,'index_error',''):extra+='\nIndexing error: '+self.index_error
        return position+'\n'+self.geometry_label.get()+'\n'+self.status.get()+'\n'+self.cache_label.get()+extra+('\n'+self.search_summary if self.search_summary else '')
    def info_dialog(self):
        messagebox.showinfo('Information',self.info_text(),parent=self.root)
    def copy_text(self,value):
        if self.trim_copy.get(): value="\n".join(line.rstrip(" \t") for line in value.split("\n"))
        # WSLg clipboard bridge can corrupt Tk X11 selections. Transfer Unicode
        # as ASCII base64 through stdin to Windows PowerShell, without shell interpolation.
        if os.name=='posix' and ('WSL_DISTRO_NAME' in os.environ or 'microsoft' in os.uname().release.lower()):
            exe=shutil.which('powershell.exe')
            if exe:
                cmd="$s=[Console]::In.ReadToEnd(); Set-Clipboard -Value ([Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($s))) -ErrorAction Stop"
                try:
                    subprocess.run([exe,'-NoProfile','-NonInteractive','-Command',cmd],input=base64.b64encode(value.encode('utf-8')),stdout=subprocess.DEVNULL,stderr=subprocess.PIPE,timeout=8,check=True)
                    self.status.set('Copied to Windows clipboard.'); return
                except (OSError,subprocess.SubprocessError): pass
        try:
            self.root.clipboard_clear(); self.root.clipboard_append(value,type='UTF8_STRING' if os.name=='posix' else 'STRING'); self.root.update_idletasks()
            self.status.set('Copied to Tk clipboard.')
        except tk.TclError as e:self.status.set('Clipboard error: '+str(e))
    def reload(self):
        if self.busy or not self.path:return
        self.playing=False; self.pending_terminal_settings=True; self.open(self.path,reload=True)
    def draw_markers(self):
        if not hasattr(self,'marker_bar'):return
        c=self.marker_bar; c.delete('all'); w=max(1,c.winfo_width()); self.marker_items=[]
        if not self.path or not self.total:return
        left=8; span=max(1,w-16)
        def x(offset):return left+span*min(1,max(0,offset/self.total))
        def rect(start,end,y0,y1,color):
            if end>start:c.create_rectangle(x(start),y0,x(end),y1,fill=color,outline='')
        rect(0,self.total,19,29,'#c5c5c5')
        for start,end in getattr(self,'parallel_running',{}):
            rect(start,end,19,29,'#dbe4ee')
            if (start,end) in getattr(self,'parallel_retry_counts',{}):rect(start,end,19,29,'#efd7b0')
        for (start,end),progress in getattr(self,'parallel_progress',{}).items():
            stop=min(end,max(start,progress.get('offset',start)))
            rect(start,stop,19,29,'#d5ac70')
        # Accepted or foreground frames take priority over tentative progress.
        if self.frames:rect(self.positions[0],self.scanned,19,29,'#62996b')
        for start,end in getattr(self,'parallel_ready',{}):rect(start,end,19,29,'#62996b')
        # Errors use a separate lane, so they cannot hide readable coverage.
        for start,end in getattr(self,'parallel_failed',set()):rect(start,end,30,33,'#ba5353')
        report=getattr(self,'index_progress',{})
        if report:c.create_line(left,15,x(report.get('offset',0)),15,fill='#526f9b',width=2)
        if self.search_range is not None:
            lo,hi=self.search_range; c.create_line(x(lo),34,x(hi),34,fill='#9755a3',width=2)
        for b in self.settings['files'].get(self.path,{}).get('bookmarks',[]):
            bx=x(b['offset']); c.create_polygon(bx-5,1,bx+5,1,bx+5,8,bx,13,bx-5,8,fill='#a66b18',outline='#70450e'); self.marker_items.append((bx,b))
        for offset in getattr(self,'checkpoint_offsets',[]):
            bx=x(offset); c.create_polygon(bx,35,bx+4,39,bx,43,bx-4,39,fill='#526f9b',outline=''); self.marker_items.append((bx,{'name':'Saved emulator checkpoint','offset':offset,'checkpoint':True}))

        c.paint_playhead()
    def timeline_legend(self):
        # Native Tk diagram: no extra image assets or dependencies.
        win=tk.Toplevel(self.root); win.title('Timeline legend'); win.transient(self.root)
        body=ttk.Frame(win,padding=12); body.pack(fill='both',expand=True)
        ttk.Label(body,text='Timeline: cache coverage and navigation',font=('TkDefaultFont',11,'bold')).pack(anchor='w',pady=(0,8))
        example=tk.Canvas(body,width=520,height=78,bg='#e5e5e5',highlightthickness=0)
        example.pack(fill='x',pady=(0,8))
        def diagram(event=None):
            c=example; c.delete('all'); w=max(100,c.winfo_width()); left=10; span=w-20
            x=lambda p:left+span*p
            for a,b,color in [(0,.25,'#62996b'),(.25,.39,'#d5ac70'),(.39,.50,'#dbe4ee'),(.50,.62,'#c5c5c5'),(.62,.79,'#62996b'),(.79,.90,'#efd7b0'),(.90,1,'#c5c5c5')]:
                c.create_rectangle(x(a),24,x(b),36,fill=color,outline='')
            c.create_line(x(0),19,x(.83),19,fill='#526f9b',width=2)
            c.create_line(x(.79),39,x(.90),39,fill='#ba5353',width=3)
            c.create_line(x(.42),43,x(.57),43,fill='#9755a3',width=2)
            for p in (.18,.70):
                bx=x(p); c.create_polygon(bx-5,3,bx+5,3,bx+5,10,bx,15,bx-5,10,fill='#a66b18',outline='#70450e')
            for p in (.25,.50,.79):
                bx=x(p); c.create_polygon(bx,45,bx+4,49,bx,53,bx-4,49,fill='#526f9b',outline='')
            bx=x(.33); c.create_line(bx,22,bx,38,fill='white',width=4); c.create_line(bx,22,bx,38,fill='#20252a',width=2)
            c.create_polygon(bx-5,21,bx+5,21,bx,26,fill='#20252a',outline='white')
            for i in range(5):
                c.create_text(x(i/4),68,text=f'{i*25}%',anchor='w' if i==0 else 'e' if i==4 else 'center',fill='#292929')
        example.bind('<Configure>',diagram)
        entries=[('fill','#62996b','Green','Ready foreground cache or verified segment'),('fill','#d5ac70','Amber','Worker progress (not yet verified/readable)'),('fill','#dbe4ee','Pale blue','Worker assigned / starting'),('fill','#efd7b0','Pale amber','Retry in progress'),('fill','#c5c5c5','Gray','No rendered frames yet'),('line','#ba5353','Red line','Failed segment / retry pending'),('line','#526f9b','Blue line','Checkpoint indexing progress'),('line','#9755a3','Purple line','Search range'),('flag','#a66b18','Orange flag','User bookmark'),('diamond','#526f9b','Blue diamond','Saved emulator checkpoint'),('thumb','#20252a','Seek thumb','Current or requested byte position')]
        table=ttk.Frame(body); table.pack(fill='x')
        for row,(kind,color,name,meaning) in enumerate(entries):
            icon=tk.Canvas(table,width=30,height=19,bg='#e5e5e5',highlightthickness=0); icon.grid(row=row,column=0,padx=(0,8),pady=1)
            if kind=='fill':icon.create_rectangle(2,4,28,15,fill=color,outline='')
            elif kind=='line':icon.create_line(2,9,28,9,fill=color,width=3)
            elif kind=='flag':icon.create_polygon(10,2,20,2,20,9,15,15,10,9,fill=color,outline='#70450e')
            elif kind=='diamond':icon.create_polygon(15,3,21,9,15,15,9,9,fill=color,outline='')
            else:icon.create_line(15,3,15,16,fill=color,width=2); icon.create_polygon(10,2,20,2,15,7,fill=color,outline='')
            ttk.Label(table,text=name).grid(row=row,column=1,sticky='w',padx=(0,12)); ttk.Label(table,text=meaning).grid(row=row,column=2,sticky='w')
        ttk.Label(body,text='Click or drag the thumb to seek. Release to load the requested position.\nDouble-click to add a bookmark (or edit an existing flag). Right-click for actions.\nHover for details. Blue diamonds are persistent emulator states. Amber ranges may still need replay.',justify='left',wraplength=520).pack(anchor='w',pady=(10,8))
        ttk.Button(body,text='Close',command=win.destroy).pack(anchor='e'); win.bind('<Escape>',lambda e:win.destroy())


    def nearest_marker(self,event):
        items=[(x,b) for x,b in getattr(self,'marker_items',[]) if bool(b.get('checkpoint'))==(event.y>=35) and (event.y>=35 or event.y<=13)]
        return min(items,key=lambda item:abs(item[0]-event.x))[1] if items and min(abs(x-event.x) for x,b in items)<=7 else None
    def hide_tip(self):
        if self.tip is not None:self.tip.destroy(); self.tip=None
        self.marker_tip_label=None; self.tip_bookmark=None
    def marker_hover(self,event):
        if not self.path:return
        b=self.nearest_marker(event)
        if b is None:
            offset=self.axis_offset(event)
            b={'name':timeline_state(self,offset),'offset':offset}
        if self.tip is not None and getattr(self,'tip_bookmark',None)==b:return
        if self.tip is None or not getattr(self,'marker_tip_label',None) or not self.marker_tip_label.winfo_exists():
            self.hide_tip(); self.tip=tk.Toplevel(self.root); self.tip.wm_overrideredirect(True)
            self.marker_tip_label=tk.Label(self.tip,background='#ffffdc',foreground='#222222',relief='solid',borderwidth=1,padx=6,pady=4); self.marker_tip_label.pack()
        self.tip_bookmark=b
        self.marker_tip_label.configure(text=f"{b['name']}  |  {b['offset']/max(1,self.total):.2%}  |  {b['offset']:,} B")
        self.tip.geometry(f'+{event.x_root+12}+{event.y_root+18}')
    def axis_offset(self,event):
        w=event.widget.winfo_width()
        return round(self.total*min(1,max(0,(event.x-8)/max(1,w-16))))
    def cancel_marker_click(self):
        if self.marker_pending is not None:
            self.root.after_cancel(self.marker_pending); self.marker_pending=None
    def marker_click(self,event):
        self.cancel_marker_click()
        if not self.path or self.busy:return 'break'
        self.marker_bar.focus_set(); self.playing=False
        self.timeline_double=False; self.timeline_drag=False; self.timeline_press_x=event.x
        self.marker_bar.drag_offset=None
        return 'break'


    def marker_drag(self,event):
        if self.busy or not self.path or self.timeline_press_x is None or self.timeline_double:return 'break'
        if not self.timeline_drag and abs(event.x-self.timeline_press_x)<3:return 'break'
        self.timeline_drag=True; self.cancel_marker_click(); self.hide_tip()
        self.marker_bar.drag_offset=self.axis_offset(event); self.marker_bar.paint_playhead()
        return 'break'


    def marker_release(self,event):
        if self.busy or not self.path or self.timeline_double or self.timeline_press_x is None:
            self.timeline_double=False; self.timeline_press_x=None; self.timeline_drag=False; self.marker_bar.drag_offset=None; self.marker_bar.paint_playhead(); return 'break'
        dragged=self.timeline_drag or abs(event.x-self.timeline_press_x)>=3
        self.timeline_drag=False; self.timeline_press_x=None; self.marker_bar.drag_offset=None
        b=None if dragged else self.nearest_marker(event)
        target=b['offset'] if b else self.axis_offset(event)
        self.cancel_marker_click(); self.hide_tip()
        path=self.path
        def go():
            self.marker_pending=None
            if self.path==path and not self.busy:self.request('byte',target)
            elif self.path==path:self.marker_bar.set(self.visible_offset())
        if dragged:
            # Dragging only moves the thumb; a single seek is issued on release.
            self.marker_bar.paint_playhead(); go()
        else:
            # A second press can still turn a click into bookmark editing.
            self.marker_pending=self.root.after(500,go)
        return 'break'
    def marker_double(self,event):
        self.cancel_marker_click(); self.hide_tip()
        self.timeline_double=True; self.timeline_press_x=None; self.timeline_drag=False; self.marker_bar.drag_offset=None; self.marker_bar.paint_playhead()
        if self.busy or not self.path:return 'break'
        b=self.nearest_marker(event)
        if b and not b.get('checkpoint'):self.edit_bookmark(b)
        else:self.add_bookmark(b['offset'] if b else self.axis_offset(event))
        return 'break'
    def marker_menu(self,event,slider=False):
        self.cancel_marker_click(); self.hide_tip()
        if not self.path:return 'break'
        self.playing=False
        b=None if slider else self.nearest_marker(event)
        offset=b['offset'] if b else self.axis_offset(event)
        menu=tk.Menu(self.root,tearoff=False)
        clicked=self.axis_offset(event)
        failed=next((j for j in sorted(getattr(self,'parallel_failed',set())) if j[0]<=clicked<j[1] or clicked==self.total==j[1]),None)
        if failed:
            menu.add_command(label='Retry this failed segment',command=lambda:self.retry_background(failed))
            menu.add_command(label='Error details',command=lambda:messagebox.showinfo('Segment error',self.parallel_failure_details.get(failed,'No details available.'),parent=self.root))
        if getattr(self,'parallel_failed',set()):menu.add_command(label='Retry all failed segments',command=self.retry_background)
        if failed or getattr(self,'parallel_failed',set()):menu.add_separator()
        menu.add_command(label='Add bookmark...',command=lambda:self.add_bookmark(offset),state='disabled' if self.busy else 'normal')
        if b and not b.get('checkpoint'):
            menu.add_command(label='Rename...',command=lambda:self.edit_bookmark(b),state='disabled' if self.busy else 'normal')
            menu.add_command(label='Delete bookmark',command=lambda:self.edit_bookmark(b,delete=True),state='disabled' if self.busy else 'normal')
        menu.add_command(label='Go here',command=lambda:self.request('byte',offset),state='disabled' if self.busy else 'normal')
        menu.add_command(label='Timeline legend...',command=self.timeline_legend)
        try:menu.tk_popup(event.x_root,event.y_root)
        finally:menu.grab_release()
        return 'break'
    def edit_bookmark(self,b,delete=False):
        if not self.path or self.busy:return
        self.playing=False
        items=self.settings['files'].get(self.path,{}).get('bookmarks',[])
        if b not in items:return
        if delete:
            if not messagebox.askyesno('Bookmark',f"Delete bookmark {b['name']}?",parent=self.root):return
            items.remove(b)
        else:
            name=simpledialog.askstring('Bookmark','New name:',initialvalue=b['name'],parent=self.root)
            if not name or not name.strip():return
            b['name']=name.strip()
        self.remember(); self.draw_markers()
    def update_cache_label(self):
        try:
            now=time.monotonic()
            if now-getattr(self,'last_cache_measure',-100)>3:
                folder=getattr(self,'parallel_folder',None)
                self.parallel_cache_bytes=sum(p.stat().st_size for p in folder.iterdir() if p.is_file()) if folder else 0
                self.disk_cache_bytes=sum(p.stat().st_size for p in CACHE_DIR.rglob('*.cp')) if CACHE_DIR.exists() else 0; self.last_cache_measure=now
                anchor=getattr(self,'anchor_folder',None)
                self.anchor_cache_bytes=sum(p.stat().st_size for p in anchor.glob('*.cp') if p.is_file()) if anchor else 0
                self.checkpoint_offsets=sorted(int(p.stem) for p in self.cp_dir.glob('*.cp') if p.stem.isdigit()) if hasattr(self,'cp_dir') else []
                self.draw_markers()
            temporary=self.frames[-1][1]+self.frames[-1][2] if self.frames and not getattr(self,'cache_shared',False) else 0
            temporary+=getattr(self,'parallel_cache_bytes',0)
            temporary+=getattr(self,'anchor_cache_bytes',0)
            plain=getattr(self,'plain_folder',None)
            if plain is not None:
                try:temporary+=(plain/'plain.bin').stat().st_size
                except OSError:pass
            self.cache_label.set(f'Session cache: {temporary/1048576:.2f} MiB | checkpoints (all logs): {getattr(self,"disk_cache_bytes",0)/1048576:.2f} MiB | gray area = outside terminal')
        except OSError:pass
    def retry_background(self,job=None):
        count=retry_failed_segments(self,job)
        if not count:
            self.status.set('No failed segments to retry.'); return
        self.preload.set(True); self.preload_paused=False; self.last_parallel_poll=-100
        self.status.set(f'Requeued {count} failed segments.')
        self.draw_markers(); self.update_background_label()
    def resume_background(self):
        self.preload.set(True); self.preload_paused=False
        count=retry_failed_segments(self)
        self.index_error=''; self.last_parallel_poll=-100
        if not getattr(self,'parallel_failure_details',{}):self.parallel_error=''
        self.status.set(f'Analysis resumed; retrying {count} failed segments.' if count else 'Background analysis resumed.')
    def pause_background(self):
        self.preload_paused=True; self.parallel_pause(); self.status.set('Background analysis paused.')
    def toggle_background(self):
        if self.preload.get():self.resume_background()
        else:self.pause_background()
    def stop(self):
        foreground=self.playing or self.busy
        self.playing=False; self.cancel.set()
        if not foreground:self.pause_background()
    def find_dialog(self):
        if self.busy or not self.frames:return
        self.playing=False
        win=tk.Toplevel(self.root); win.title('Find text'); win.transient(self.root); win.grab_set()
        body=ttk.Frame(win,padding=14); body.pack(fill='both',expand=True)
        term=tk.StringVar(value=self.query.get()); mode=tk.StringVar(value=self.search_mode.get()); regex=tk.BooleanVar(value=self.search_regex.get()); case=tk.BooleanVar(value=self.search_case.get())
        entry=ttk.Entry(body,textvariable=term,width=58); entry.pack(fill='x',pady=(0,8)); entry.focus_set(); entry.selection_range(0,'end')
        for value,label in [('raw','Raw log (fastest)'),('plain','ANSI-stripped log (no emulation)'),('screen','Reconstructed terminal screens')]:
            ttk.Radiobutton(body,text=label,variable=mode,value=value).pack(anchor='w')
        ttk.Checkbutton(body,text='Regular expressions (Python re)',variable=regex).pack(anchor='w',pady=(8,0))
        ttk.Checkbutton(body,text='Match case',variable=case).pack(anchor='w')
        ttk.Label(body,text='Fast modes: byte regex (dot and classes match bytes), ASCII case matching.\nScreens: Unicode regex. Stop cancels fast searches.',justify='left').pack(anchor='w',pady=8)
        buttons=ttk.Frame(body); buttons.pack(fill='x')
        def go(direction,entire=False):
            if not term.get():return
            try:compile_search(term.get(),regex.get(),case.get(),None if mode.get()=='screen' else self.active_params['enc'])
            except (re.error,UnicodeError,LookupError,ValueError,OverflowError) as e:messagebox.showerror('Search',str(e),parent=win); return
            self.query.set(term.get()); self.search_mode.set(mode.get()); self.search_regex.set(regex.get()); self.search_case.set(case.get()); self.last_fast_hit=None
            win.destroy(); self.search(direction,fresh=True,entire=entire)
        ttk.Button(buttons,text='Backward',command=lambda:go(-1)).pack(side='left')
        ttk.Button(buttons,text='Forward',command=lambda:go(1),style='Accent.TButton').pack(side='left',padx=5)
        ttk.Button(buttons,text='Cancel',command=win.destroy).pack(side='right')
        ttk.Button(body,text='From start of log',command=lambda:go(1,True)).pack(anchor='w',pady=(6,0))
        win.bind('<Return>',lambda e:go(1)); win.bind('<Escape>',lambda e:win.destroy())

    def cleanup_fast_search(self):
        proc=self.fast_proc; self.fast_proc=None
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:proc.wait(timeout=1)
            except subprocess.TimeoutExpired:proc.kill(); proc.wait()
        if self.fast_folder is not None:shutil.rmtree(self.fast_folder,ignore_errors=True); self.fast_folder=None

    def cleanup_plain_search(self):
        if self.plain_folder is not None:shutil.rmtree(self.plain_folder,ignore_errors=True); self.plain_folder=None

    def start_fast_search(self,direction,fresh,entire=False):
        origin=self.visible_offset(); key=(self.path,self.query.get(),self.search_mode.get(),self.search_regex.get(),self.search_case.get())
        previous=self.last_fast_hit
        boundary=(0 if direction>0 else self.total) if entire else origin
        if not fresh and previous and previous[0]==key and origin==previous[2]:
            start,end=previous[1:]; boundary=(end if end>start else end+1) if direction>0 else start
        if boundary>self.total:
            self.search_summary='No further match (end of log).'; messagebox.showinfo('Search',self.search_summary,parent=self.root); return
        try:
            self.fast_folder=Path(tempfile.mkdtemp(prefix='search-',dir=DATA_DIR))
            if self.search_mode.get()=='plain' and self.plain_folder is None:self.plain_folder=Path(tempfile.mkdtemp(prefix='search-plain-',dir=DATA_DIR))
        except OSError as e:
            self.cleanup_fast_search(); messagebox.showerror('Search',str(e),parent=self.root); return
        self.fast_boundary=boundary; self.fast_direction=direction; self.fast_key=key; self.fast_prefix=self.search_regex.get() and direction<0
        self.search_range=(boundary,boundary); self.search_summary='Searching log...'; self.cancel.clear(); self.busy=True; self.job=('fast-search',None)
        args=dict(folder=str(self.fast_folder),path=self.path,signature=self.signature,term=self.query.get(),regex=self.search_regex.get(),case=self.search_case.get(),encoding=self.active_params['enc'],mode=self.search_mode.get(),boundary=boundary,direction=direction,plain_folder=str(self.plain_folder))
        try:
            job_file=self.fast_folder/'job.json'; job_file.write_text(json.dumps(args),encoding='utf-8')
            command=([sys.executable] if getattr(sys,'frozen',False) else [sys.executable,str(Path(__file__).resolve())])+['--search-worker',str(job_file)]
            self.fast_proc=subprocess.Popen(command,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
        except OSError as e:
            self.cleanup_fast_search(); self.busy=False; messagebox.showerror('Search',str(e),parent=self.root); return
        self.root.after(25,self.poll_fast_search)

    def poll_fast_search(self):
        if self.fast_proc is None:return
        data={}
        try:data=json.loads((self.fast_folder/'status.json').read_text(encoding='utf-8'))
        except (OSError,ValueError):pass
        cancelled=self.cancel.is_set()
        if cancelled or data.get('done') or self.fast_proc.poll() is not None:
            # Worker may have exited between the status read and poll.
            if not cancelled and not data.get('done'):
                try:data=json.loads((self.fast_folder/'status.json').read_text(encoding='utf-8'))
                except (OSError,ValueError):pass
            self.cleanup_fast_search(); self.busy=False
            span=data.get('span'); boundary=self.fast_boundary; direction=self.fast_direction
            if cancelled:
                if self.plain_folder is not None and not (self.plain_folder/'plain.json').exists():self.cleanup_plain_search()
                self.search_summary='Search cancelled. '+self.search_summary
            elif data.get('error') or not data.get('done'):self.search_summary='Search error: '+data.get('error','worker exited without a result')
            else:
                self.search_range=tuple(data['range'])
                self.search_summary=('Match: bytes %s - %s. '%tuple(span) if span else 'No match found. ')+f'Search range: {self.search_range[0]/max(1,self.total):.2%} - {self.search_range[1]/max(1,self.total):.2%} ({self.search_range[0]:,} - {self.search_range[1]:,} B).'
                if span:
                    self.last_fast_hit=(self.fast_key,span[0],span[1]); self.status.set(self.search_summary); self.draw_markers(); self.start_fine(span[1]); return
            self.status.set(self.search_summary); self.update_frame_counter(); self.draw_markers()
            if not cancelled:messagebox.showinfo('Search',self.search_summary,parent=self.root)
            return
        offset=data.get('offset',0 if self.fast_prefix else self.fast_boundary); phase=data.get('phase','scan'); total=max(1,self.total)
        if phase=='strip':
            label=f'Stripping ANSI: {offset/total:.1%}'; self.search_range=None
        elif self.fast_direction>0:
            self.search_range=(self.fast_boundary,max(self.fast_boundary,offset))
            label=f'Searching from {self.fast_boundary/total:.1%}: '+('regex...' if self.search_regex.get() else f'{offset/total:.1%}')
        elif self.fast_prefix:
            self.search_range=(0,min(self.fast_boundary,offset)); label=f'Backward regex: 0 - {self.fast_boundary/total:.1%} (scanning...)'
        else:
            self.search_range=(min(self.fast_boundary,offset),self.fast_boundary); label=f'Searching backward from {self.fast_boundary/total:.1%}: {offset/total:.1%}'
        self.search_summary=label; self.pos.configure(text=label); self.draw_markers(); self.root.after(50,self.poll_fast_search)

    def terminal_dialog(self):
        if self.busy:
            messagebox.showinfo('Settings','Finish or stop the current analysis first.'); return
        win=tk.Toplevel(self.root); win.title('Terminal and decoding'); win.transient(self.root); win.grab_set(); win.resizable(False,False)
        body=ttk.Frame(win,padding=16); body.pack(fill='both',expand=True)
        ttk.Label(body,textvariable=self.geometry_label).grid(row=0,column=0,columnspan=2,sticky='w',pady=(0,10))
        variables={key:tk.StringVar(value=getattr(self,key).get()) for key in ('cols','rows','enc','batch')}
        auto=tk.BooleanVar(value=self.auto_geometry.get()); graphics=tk.BooleanVar(value=self.graphics.get())
        ttk.Checkbutton(body,text='Auto geometry (scan entire log)',variable=auto).grid(row=1,column=0,columnspan=2,sticky='w')
        for row,(label,key) in enumerate([('Columns','cols'),('Rows','rows'),('Encoding','enc'),('Periodic frame interval (bytes)','batch')],2):
            ttk.Label(body,text=label).grid(row=row,column=0,sticky='w',pady=4,padx=(0,12))
            if key=='batch': widget=ttk.Combobox(body,textvariable=variables[key],values=['32','64','128','256','512','1024','2048','4096','8192','16384','32768','65536','131072'],state='readonly',width=16)
            else: widget=ttk.Entry(body,textvariable=variables[key],width=18)
            widget.grid(row=row,column=1,sticky='ew')
        ttk.Checkbutton(body,text='DEC graphics',variable=graphics).grid(row=6,column=0,columnspan=2,sticky='w')
        preload=tk.BooleanVar(value=self.preload.get()); vim=tk.BooleanVar(value=self.vim.get()); trim=tk.BooleanVar(value=self.trim_copy.get()); cp=tk.StringVar(value=self.checkpoints.get()); workers=tk.StringVar(value=self.workers.get())
        ttk.Checkbutton(body,text='Background read-ahead',variable=preload).grid(row=7,column=0,columnspan=2,sticky='w')
        ttk.Checkbutton(body,text='Vim mode (skip intermediate redraws)',variable=vim).grid(row=8,column=0,columnspan=2,sticky='w')
        ttk.Checkbutton(body,text='Trim trailing whitespace when copying',variable=trim).grid(row=9,column=0,columnspan=2,sticky='w')
        ttk.Label(body,text='Checkpoints (%)').grid(row=10,column=0,sticky='w')
        ttk.Combobox(body,textvariable=cp,values=['0','1','2','5','10'],state='normal',width=16).grid(row=10,column=1,sticky='ew')
        ttk.Label(body,text=f'Parallel workers (Auto = {default_workers()} of {available_cpus()} CPUs; 0 = off)').grid(row=11,column=0,sticky='w')
        ttk.Combobox(body,textvariable=workers,values=['Auto','0','1','2','4','7','8','16','32','64'],state='normal',width=16).grid(row=11,column=1,sticky='ew')
        fine=tk.StringVar(value=self.fine_step.get())
        ttk.Label(body,text='Shift+arrow step (units)').grid(row=12,column=0,sticky='w')
        ttk.Combobox(body,textvariable=fine,values=['1','2','4','8','16','32','64','128'],state='readonly',width=16).grid(row=12,column=1,sticky='ew')
        def apply():
            try:
                c,r=int(variables['cols'].get()),int(variables['rows'].get()); codecs.lookup(variables['enc'].get())
                if not (10<=c<=500 and 5<=r<=200):raise ValueError('Size: 10-500 columns, 5-200 rows')
                worker_count(workers.get()); workers.set('Auto' if workers.get().strip().lower()=='auto' else str(int(workers.get())))
                cp.set(str(validated_int(cp.get(),'Checkpoints (%)',0,100)))
            except Exception as e:messagebox.showerror('Settings',str(e),parent=win);return
            for key,var in variables.items():getattr(self,key).set(var.get())
            self.fine_step.set(fine.get()); self.auto_geometry.set(auto.get()); self.graphics.set(graphics.get()); self.vim.set(vim.get()); self.checkpoints.set(cp.get()); self.trim_copy.set(trim.get()); self.preload.set(preload.get()); self.workers.set(workers.get()); self.preload_paused=False; self.pending_terminal_settings=True; self.remember(); win.destroy()
            if self.path and messagebox.askyesno('Settings','Reload the current log with new settings?',parent=self.root): self.reload()
        ttk.Button(body,text='Cancel',command=win.destroy).grid(row=13,column=0,sticky='e',padx=4)
        ttk.Button(body,text='Save',command=apply,style='Accent.TButton').grid(row=13,column=1,sticky='ew')
    def restore_preferences(self):
        for key in ('cols','rows','enc','batch','speed','graphics','auto_geometry','theme','contrast','checkpoints','vim','preload','trim_copy','workers','fine_step','search_mode','search_regex','search_case'):
            if key in self.settings.get('prefs',{}): getattr(self,key).set(self.settings['prefs'][key])
        try:worker_count(self.workers.get())
        except ValueError:self.workers.set('Auto')
        try:validated_int(self.checkpoints.get(),'Checkpoints (%)',0,100)
        except ValueError:self.checkpoints.set('5')
        try:
            self.root.geometry(self.settings.get('geometry','1100x750'))
            self.font_preference=str(self.settings.get('font_family','') or '')
            self.zoom(int(self.settings.get('font_size',10))-self.font_size)
            if self.settings.get('window_state')=='zoomed': self.root.state('zoomed')
        except (ValueError,tk.TclError): pass
    def remember(self):
        self.settings['prefs']={k:getattr(self,k).get() for k in ('cols','rows','enc','batch','speed','graphics','auto_geometry','theme','contrast','checkpoints','vim','preload','trim_copy','workers','fine_step','search_mode','search_regex','search_case')}
        self.settings['geometry']=self.root.geometry(); self.settings['window_state']=self.root.state(); self.settings['font_size']=self.font_size; self.settings['font_family']=self.font_preference
        if self.path and self.frames and not self.busy:
            rec=self.settings['files'].setdefault(self.path,{})
            rec.update(offset=self.visible_offset(), fine=self.fine_offset is not None, view=[self.text.xview()[0],self.text.yview()[0]], params=self.active_params, signature=self.signature)
        try:
            with data_lock(self.settings_path+'.lock'):
                try:
                    with open(self.settings_path,encoding='utf-8') as f: disk=json.load(f)
                except (OSError,ValueError): disk={}
                merged=merge_settings(disk,self.settings,self.path)
                tmp=self.settings_path+'.tmp'
                with open(tmp,'w',encoding='utf-8') as f: json.dump(merged,f,ensure_ascii=False,indent=2)
                os.replace(tmp,self.settings_path)
                for k,v in merged['files'].items():
                    if k!=self.path: self.settings['files'][k]=v
                if self.settings['recent']!=merged['recent']:
                    self.settings['recent']=merged['recent']; self.refresh_recent()
        except OSError as e: self.status.set('Could not save settings: '+str(e))
    def autosave(self):
        self.remember(); self.root.after(10000,self.autosave)
    def cleanup_anchors(self):
        if getattr(self,"anchor_folder",None):shutil.rmtree(self.anchor_folder,ignore_errors=True)
        self.anchor_folder=None
    def close(self):
        self.cleanup_fast_search(); self.cleanup_plain_search(); self.parallel_reset(); self.cleanup_anchors(); self.remember(); self.hide_tip();
        if getattr(self,"tokens",None) is not None:self.tokens.close()
        if self.source:self.source.close()
        if self.cache:self.cache.close()
        self.root.destroy()
    def refresh_recent(self):
        self.recent_menu.delete(0,'end')
        for path in self.settings['recent']:
            self.recent_menu.add_command(label=path,command=lambda p=path:self.open(p))
    def add_bookmark(self,offset=None):
        if not self.path or not self.frames or self.busy:return
        self.playing=False
        name=simpledialog.askstring('Bookmark','Name:',parent=self.root)
        if not name or not name.strip():return
        self.settings['files'].setdefault(self.path,{}).setdefault('bookmarks',[]).append({'name':name.strip(),'offset':self.visible_offset() if offset is None else max(0,min(self.total,int(offset)))})
        self.remember(); self.draw_markers()
    def bookmarks(self):
        if not self.path or self.busy:return
        self.playing=False
        items=self.settings['files'].setdefault(self.path,{}).setdefault('bookmarks',[])
        win=tk.Toplevel(self.root); win.title('Bookmarks'); win.geometry('600x300'); win.transient(self.root); win.grab_set()
        lb=tk.Listbox(win); lb.pack(fill='both',expand=True)
        def refresh():
            lb.delete(0,'end')
            for b in items:lb.insert('end',f"{b['name']}  |  {b['offset']:,} B")
        def selected():return lb.curselection()[0] if lb.curselection() else None
        def go():
            i=selected()
            if i is not None:win.destroy(); self.request('byte',items[i]['offset'])
        def rename():
            i=selected()
            if i is not None:
                name=simpledialog.askstring('Bookmark','New name:',initialvalue=items[i]['name'],parent=win)
                if name and name.strip():items[i]['name']=name.strip(); refresh(); self.remember(); self.draw_markers()
        def delete():
            i=selected()
            if i is not None:items.pop(i); refresh(); self.remember(); self.draw_markers()
        bar=ttk.Frame(win); bar.pack(fill='x')
        for label,fn in [('Go to',go),('Rename',rename),('Delete',delete)]:ttk.Button(bar,text=label,command=fn).pack(side='left')
        lb.bind('<Double-1>',lambda e:go()); refresh()
    def home_view(self):
        self.text.xview_moveto(0); self.text.yview_moveto(0)
    def set_terminal_font(self, size, preference):
        size=max(6,min(30,int(size)))
        font=terminal_font(self.root,size,preference)
        self.font_size=size; self.font_preference=preference
        self.base_font.configure(family=font.actual('family'),size=size)
        for key,styled in self.fonts.items():
            configure_cell_style(styled,self.base_font,*key)

    def zoom(self, delta):
        self.set_terminal_font(self.font_size+delta,self.font_preference)

    def font_dialog(self):
        self.playing=False
        win=tk.Toplevel(self.root); win.title('Terminal font'); win.transient(self.root)
        body=ttk.Frame(win,padding=12); body.pack(fill='both',expand=True)
        body.columnconfigure(1,weight=1)
        name=tk.StringVar(value=self.font_preference or 'Auto')
        size=tk.StringVar(value=str(self.font_size))
        available=sorted({n for n in tkfont.families(self.root) if not n.startswith('@')},key=str.casefold)
        # Use the inexpensive fixed metric as a prefilter; validate actual advances.
        fixed=[]
        for n in available:
            probe=tkfont.Font(root=self.root,family=n,size=self.font_size)
            if probe.metrics('fixed') and named_fixed_font(self.root,self.font_size,n): fixed.append(n)
        ttk.Label(body,text='Font family').grid(row=0,column=0,sticky='w',padx=(0,8))
        combo=ttk.Combobox(body,textvariable=name,values=['Auto']+fixed,width=32); combo.grid(row=0,column=1,sticky='ew')
        ttk.Label(body,text='Size (6-30)').grid(row=1,column=0,sticky='w',pady=6)
        ttk.Spinbox(body,from_=6,to=30,textvariable=size,width=8).grid(row=1,column=1,sticky='w')
        preview_font=tkfont.Font(root=self.root,font=self.base_font)
        preview=tk.Label(body,text='iiiiiiiiii | 0123456789\nWWWWWWWWWW | ABCDEFGHIJ\n    public class Matrix { }\n    | +-  Unicode: '+chr(322)+chr(261)+chr(243),justify='left',anchor='w',font=preview_font,background='#111827',foreground='#eeeeee',padx=8,pady=8)
        preview.grid(row=2,column=0,columnspan=2,sticky='ew',pady=6)
        note=tk.StringVar(); ttk.Label(body,textvariable=note,wraplength=390).grid(row=3,column=0,columnspan=2,sticky='w')
        def validate(*args):
            try:
                n=int(size.get()); requested=name.get().strip()
                if not 6<=n<=30: raise ValueError('Size must be between 6 and 30.')
                font=terminal_font(self.root,n) if requested.casefold()=='auto' else named_fixed_font(self.root,n,requested)
                if font is None: raise ValueError('Font unavailable or not fixed-width.')
                preview_font.configure(family=font.actual('family'),size=n)
                note.set('Selected: '+font.actual('family')+' | '+str(cell_width(font))+' px/cell')
                return n,'' if requested.casefold()=='auto' else font.actual('family')
            except (ValueError,tk.TclError) as e:
                note.set(str(e)); return None
        def apply():
            result=validate()
            if result is None: return
            self.set_terminal_font(*result); self.remember(); win.destroy()
        name.trace_add('write',validate); size.trace_add('write',validate)
        buttons=ttk.Frame(body); buttons.grid(row=4,column=0,columnspan=2,sticky='e',pady=(10,0))
        ttk.Button(buttons,text='Cancel',command=win.destroy).pack(side='left',padx=4)
        ttk.Button(buttons,text='Apply',command=apply).pack(side='left')
        win.bind('<Escape>',lambda e:win.destroy()); win.bind('<Return>',lambda e:apply())
        validate(); win.grab_set(); combo.focus_set()

    def key_jump(self,event,n):
        if isinstance(event.widget,(tk.Entry,ttk.Entry,ttk.Combobox,tk.Listbox)):return
        self.jump(n); return 'break'
    def key_unit(self,event,n):
        if isinstance(event.widget,(tk.Entry,ttk.Entry,ttk.Combobox,tk.Listbox)):return
        self.step_units(n); return 'break'
    def step_units(self,n,playing=False):
        if self.busy or not self.frames:return False
        if not playing:self.playing=False
        if self.navigator is None:self.navigator=UnitNavigator(self.path,self.active_params['enc'])
        offsets=[x for x,_ in safe_anchor_files(self.anchor_folder,self.total)]
        if self.cp_pct:offsets.extend(x for x,_ in safe_anchor_files(self.cp_dir,self.total))
        if self.fine_replay is not None:offsets.extend(self.fine_replay.anchors)
        origin=self.visible_offset(); target=self.navigator.move(origin,n,offsets)
        if playing and target>origin:
            # Never jump across a semantic boundary during playback: show it first.
            with open(self.path,'rb') as f, mmap.mmap(f.fileno(),0,access=mmap.ACCESS_READ) as data:
                target=next((pos for pos,_ in screen_events(data,origin,target) if pos>origin),target)
            consumed=bisect.bisect_right(self.navigator.boundaries,target)-bisect.bisect_right(self.navigator.boundaries,origin)
            self.play_fraction+=max(0,n-max(1,consumed))
        if target==origin:return False
        self.start_fine(target); return True
    def key_fine(self,event,n):
        if isinstance(event.widget,(tk.Entry,ttk.Entry,ttk.Combobox,tk.Listbox)):return
        self.step_units(n*int(self.fine_step.get())); return 'break'
    def visible_offset(self):
        return self.fine_offset if self.fine_offset is not None else self.positions[self.index]
    def visible_text(self):
        if self.fine_rows is not None:return '\n'.join(''.join(t for t,_ in row).rstrip() for row in self.fine_rows)
        return self.frame(self.index)
    def step_bytes(self,direction):
        if self.busy or not self.frames:return
        self.playing=False
        try:
            target=max(0,min(self.total,self.visible_offset()+direction*max(1,min(128,int(self.fine_step.get())))))
            if target==self.visible_offset():return
            self.start_fine(target)
        except Exception as e:
            messagebox.showerror('Byte step',str(e),parent=self.root)
    def cached_rows_at(self,target):
        i=bisect.bisect_right(self.positions,target)-1
        if i>=0 and self.positions[i]==target and (target!=self.total or self.eof):
            return self.styled_frame(i)
        for (start,end),(meta,path,_) in self.parallel_ready.items():
            if not start<=target<=end:continue
            frames=meta['frames']; i=bisect.bisect_right(frames,target,key=lambda f:f[0])-1
            if i>=0 and frames[i][0]==target:
                _,off,size=frames[i]
                try:
                    with path.open('rb') as f:
                        f.seek(off); return json.loads(zlib.decompress(f.read(size)))
                except (OSError,ValueError,zlib.error):continue
        return None
    def start_fine(self,target):
        try:
            # A fine preview can use an existing rendered frame only at its exact offset.
            # For intervening positions it needs a full emulator state (anchors/checkpoints).
            target=max(0,min(self.total,int(target)))
            rows=self.cached_rows_at(target)
            if rows is not None:
                self.fine_rows=rows; self.fine_offset=target
                self.slider.set(target); self.render_rows(rows)
                if self.resume_view:
                    self.text.xview_moveto(self.resume_view[0]); self.text.yview_moveto(self.resume_view[1]); self.resume_view=None
                self.update_frame_counter(); self.status.set('Exact screen from cache.')
                if self.playing:self.schedule_play()
                return
            if self.fine_replay is None:
                self.fine_replay=FineReplay(self.path,self.active_params,self.cp_dir,self.total,bool(self.cp_pct))
                self.fine_replay.disk_anchors=self.anchor_folder
                self.fine_replay.reset(target)
            # The live decoder can seed the independent preview when it is
            # at a safe earlier boundary. Avoid starting from zero needlessly.
            if self.scanned<=target and self.scanned not in self.fine_replay.anchors and not self.eof and self.filter.state=='text' and not self.decoder.getstate()[0]:
                self.fine_replay.remember_anchor(self.scanned,self.screen,self.decoder,self.stream)
            self.fine_target=self.fine_replay.begin(target); self.last_fine_recheck=time.monotonic()
            self.cancel.clear(); self.busy=True; self.job=('fine',self.fine_target)
            self.root.after(1,self.fine_work)
        except Exception as e:
            self.busy=False; messagebox.showerror('Byte step',str(e),parent=self.root)
    def fine_work(self):
        try:
            if self.cancel.is_set():
                self.busy=False; self.playing=False; self.slider.set(self.visible_offset()); self.update_frame_counter(); self.status.set('Byte step cancelled.'); return
            now=time.monotonic()
            if self.fine_target-self.fine_replay.offset>262144 and now-getattr(self,'last_fine_recheck',0)>.25:
                self.fine_replay.begin(self.fine_target); self.last_fine_recheck=now
            if self.fine_replay.advance_to(self.fine_target,time.monotonic()+0.025):
                self.fine_rows=self.fine_replay.rows(); self.fine_offset=self.fine_target
                self.busy=False; self.slider.set(self.fine_offset); self.render_rows(self.fine_rows)
                if self.resume_view:
                    self.text.xview_moveto(self.resume_view[0]); self.text.yview_moveto(self.resume_view[1]); self.resume_view=None
                self.update_frame_counter(); self.status.set('Exact preview; frames and checkpoints unchanged.')
                if self.playing:self.schedule_play()
            else:
                self.pos.configure(text=f'Rebuilding emulator: {min(1,self.fine_replay.offset/max(1,self.fine_target)):.1%} | {human_size(self.fine_replay.offset)} / {human_size(self.fine_target)}')
                self.root.after(1,self.fine_work)
        except Exception as e:
            self.busy=False; self.playing=False; self.fine_replay=None; self.update_frame_counter(); messagebox.showerror('Byte step',str(e),parent=self.root)
    def initial_directory(self):
        for path in ([self.path] if self.path else []) + self.settings.get('recent',[]):
            parent=os.path.dirname(path)
            if os.path.isdir(parent):return parent
        return os.getcwd()
    def choose_log(self):
        self.playing=False
        path=filedialog.askopenfilename(parent=self.root,title='Open terminal log',initialdir=self.initial_directory(),filetypes=[('All files','*'),('PuTTY logs','*.log'),('Text files','*.txt')])
        if not path:return None
        try:size=human_size(os.path.getsize(path))
        except OSError as e:
            messagebox.showerror('File',str(e),parent=self.root);return None
        if messagebox.askokcancel('Open log',f'{os.path.basename(path)}\nSize: {size}\n\nOpen file?',parent=self.root):return path
        return None
    def open(self,path=None,reload=False):
        if self.busy:return
        if path is None: path=self.choose_log()
        if not path:return
        path=os.path.abspath(path); self.remember()
        try:
            st=os.stat(path); signature=[st.st_size,st.st_mtime_ns]
        except OSError as e:messagebox.showerror('File',str(e));return
        rec=self.settings['files'].get(path,{})
        if rec.get('signature')!=signature: rec={}; self.settings['files'][path]=rec
        resume=rec.get('offset',0)
        if resume and not reload and not messagebox.askyesno('Resume','Return to the last position?',parent=self.root):resume=0
        for key,value in rec.get('params',{}).items():
            if key != 'vim' and not getattr(self,'pending_terminal_settings',False):getattr(self,key).set(value)
        try:
            c,r=int(self.cols.get()),int(self.rows.get()); enc=self.enc.get(); codecs.lookup(enc)
            if self.auto_geometry.get():
                c,r,description,evidence=scan_geometry(path,c,r)
                self.cols.set(str(c)); self.rows.set(str(r))
                self.geometry_label.set(f'{c} x {r} | {description}')
            else: self.geometry_label.set(f'{c} x {r} | manual')
            if not (10<=c<=500 and 5<=r<=200):raise ValueError('Size: 10-500 columns, 5-200 rows')
        except Exception as e:messagebox.showerror('Settings',str(e));return
        self.cancel_marker_click(); self.hide_tip(); self.timeline_press_x=None; self.timeline_drag=False; self.timeline_double=False; self.marker_bar.drag_offset=None
        self.cleanup_plain_search(); self.parallel_reset(); self.cleanup_anchors(); self.anchor_folder=Path(tempfile.mkdtemp(prefix="anchors-",dir=DATA_DIR)); self.navigator=UnitNavigator(path,enc); self.pending_terminal_settings=False; self.playing=False; self.preload_paused=False; self.reset_view=True
        if getattr(self,"tokens",None) is not None:self.tokens.close()
        if self.source: self.source.close()
        if self.cache: self.cache.close()
        self.root.title(os.path.basename(path)+' - Terminal Log Replayer v30')
        self.fine_replay=None; self.fine_rows=None; self.fine_offset=None; self.search_summary=''; self.search_range=None; self.last_fast_hit=None
        self.path=path; self.signature=signature; self.active_params={k:getattr(self,k).get() for k in ('cols','rows','enc','batch','graphics','auto_geometry','vim')}
        self.settings['recent']=[path]+[p for p in self.settings['recent'] if p!=path][:14]; self.refresh_recent()
        self.source=open(path,'rb'); self.cache=tempfile.TemporaryFile(dir=DATA_DIR); self.cache_shared=False; self.total=os.path.getsize(path)
        self.frames=[]; self.positions=[]; self.frame_base=1; self.index=0; self.scanned=0; self.eof=False; self.prev=None
        self.screen=Terminal(c,r); self.filter=Filter(); self.stream=pyte.Stream(self.screen); self.stream.use_utf8=not self.graphics.get(); self.decoder=codecs.getincrementaldecoder(enc)(errors='replace')
        self.block_size=int(self.batch.get()); self.anchor_slot=-1; self.cp_init(); self.parallel_plan(); self.tokens=self.token_stream(); self.lines_cache=[[] for _ in range(r)]; self.first_render=True; self.play_clock=time.monotonic(); self.append_frame(0,[row_data(self.screen.buffer[y],c) for y in range(r)]); self.show(0)
        self.status.set('Log opened. On-demand analysis.'); self.resume_view=rec.get('view') if resume else None
        if resume and rec.get('fine'):
            self.start_fine(resume)
        elif resume:self.request('byte',resume)
        else:self.request('index',1)
    def style_colors(self,style):
        fg,bg,*_=style; background,foreground,palette=THEMES.get(self.theme.get(),THEMES['Dark'])
        fg=palette.get(fg,color(fg,foreground)); bg=palette.get(bg,color(bg,background))
        if style[5]:fg,bg=bg,fg
        if self.contrast.get():fg=contrast_fg(fg,bg)
        return fg,bg
    def apply_theme(self):
        bg,fg,_=THEMES.get(self.theme.get(),THEMES['Dark']); self.text.configure(background='#c8c8c8',foreground=fg,insertbackground=fg); self.text.tag_configure('terminal_edge',background=bg,foreground=fg)
        for style,name in self.tags.items():
            fg,bg=self.style_colors(style); self.text.tag_configure(name,foreground=fg,background=bg)
    def cp_init(self):
        self.cp_root=CACHE_DIR
        self.cp_pct=int(self.checkpoints.get())
        self.cp_step=max(self.block_size, ((self.total*self.cp_pct+100*self.block_size-1)//(100*self.block_size))*self.block_size)
        key=json.dumps([self.path,self.signature,self.active_params,version('pyte'),'v25-events-grid',self.cp_pct],sort_keys=True)
        self.cp_dir=self.cp_root/hashlib.sha256(key.encode()).hexdigest()
        self.cp_next=1; self.last_vim_frame=0; self.cp_error=None; self.checkpoint_offsets=sorted(int(p.stem) for p in self.cp_dir.glob('*.cp') if p.stem.isdigit())
    def clear_checkpoints(self):
        if not self.path:return
        if self.busy:
            messagebox.showinfo('Checkpoints','Stop the current analysis first.'); return
        import shutil
        if messagebox.askyesno('Checkpoints','Delete checkpoints for the current log and settings?'):
            self.parallel_reset(keep_active=True); self.fine_replay=None; shutil.rmtree(self.cp_dir,ignore_errors=True); self.checkpoint_offsets=[]; self.cp_next=1; self.last_cache_measure=-100; self.update_cache_label(); self.draw_markers()
            self.preload_paused=False
            self.status.set('Checkpoints deleted. Bookmarks preserved.')
            if self.path and not self.busy and self.preload.get() and messagebox.askyesno('Checkpoints','Rebuild checkpoints from the beginning of the log?',parent=self.root): self.reload()
    def clear_history(self,missing_only):
        if not messagebox.askyesno('History','Remove missing files from history?' if missing_only else 'Clear the recent files list?',parent=self.root):return
        try:
            with data_lock(self.settings_path+'.lock'):
                try: disk=json.loads(Path(self.settings_path).read_text(encoding='utf-8'))
                except FileNotFoundError: disk=self.settings.copy()
                disk['recent']=[p for p in disk.get('recent',[]) if os.path.isfile(p)] if missing_only else []
                tmp=Path(self.settings_path+'.tmp'); tmp.write_text(json.dumps(disk,ensure_ascii=False,indent=2),encoding='utf-8'); os.replace(tmp,self.settings_path)
                self.settings['recent']=disk['recent']; self.refresh_recent()
        except (OSError,ValueError) as e:messagebox.showerror('History',str(e),parent=self.root)

    def manage_cache(self):
        if self.busy:
            messagebox.showinfo('Cache','Stop analysis first.',parent=self.root); return
        self.stop(); self.pause_background()
        win=tk.Toplevel(self.root); win.title('Manage checkpoints'); win.geometry('920x410'); win.transient(self.root)
        ttk.Label(win,text='Only checkpoints are deleted. Close other instances before cleaning.').pack(anchor='w',padx=8,pady=8)
        panel=ttk.Frame(win); panel.pack(fill='both',expand=True,padx=8)
        tree=ttk.Treeview(panel,columns=('name','size','date','count'),show='headings',selectmode='extended')
        for k,title,width in [('name','Log / cache ID',460),('size','Size',100),('date','Modified',150),('count','Points',70)]:
            tree.heading(k,text=title); tree.column(k,width=width,stretch=k=='name')
        sy=ttk.Scrollbar(panel,orient='vertical',command=tree.yview); sy.pack(side='right',fill='y'); tree.configure(yscrollcommand=sy.set); tree.pack(fill='both',expand=True)
        summary=ttk.Label(win); summary.pack(anchor='w',padx=8,pady=4)
        entries={}
        def refresh():
            tree.delete(*tree.get_children()); entries.clear(); total=0
            # Recover labels for older caches when saved settings match.
            known={}
            for path,rec in self.settings.get('files',{}).items():
                if isinstance(rec,dict) and 'signature' in rec and 'params' in rec:
                    key=json.dumps([path,rec['signature'],rec['params'],version('pyte'),'v11'],sort_keys=True)
                    known[hashlib.sha256(key.encode()).hexdigest()]=path
            for folder in sorted(CACHE_DIR.glob('*')):
                if not folder.is_dir() or folder.is_symlink() or not re.fullmatch('[0-9a-f]{64}',folder.name):continue
                try:
                    files=[p for p in folder.glob('*.cp') if p.is_file()]; stats=[p.stat() for p in files]
                    size=sum(x.st_size for x in stats); stamp=max((x.st_mtime for x in stats),default=folder.stat().st_mtime)
                    name=known.get(folder.name,'Unknown: '+folder.name[:20])
                    try:name=json.loads((folder/'owner.json').read_text(encoding='utf-8')).get('path',name)
                    except (OSError,ValueError):pass
                    if folder==getattr(self,'cp_dir',None):name='[Active] '+name
                    total+=size; entries[folder.name]=folder
                    tree.insert('', 'end',iid=folder.name,values=(name,human_size(size),time.strftime('%Y-%m-%d %H:%M',time.localtime(stamp)),len(files)))
                except OSError:continue
            summary.configure(text=f'Total checkpoints: {human_size(total)} | directories: {len(entries)}')
        def remove(all_items=False):
            ids=list(entries) if all_items else tree.selection()
            if not ids:return
            if not messagebox.askyesno('Cache',f'Delete {len(ids)} checkpoint sets? Logs and bookmarks will be preserved.',parent=win):return
            failures=[]
            for key in ids:
                try:shutil.rmtree(entries[key])
                except OSError as e:failures.append(str(e))
            self.last_cache_measure=-100; self.update_cache_label(); self.draw_markers(); refresh()
            if failures:messagebox.showerror('Cache','\n'.join(failures),parent=win)
        buttons=ttk.Frame(win); buttons.pack(fill='x',padx=8,pady=8)
        ttk.Button(buttons,text='Delete selected',command=remove).pack(side='left')
        ttk.Button(buttons,text='Delete all',command=lambda:remove(True)).pack(side='left',padx=4)
        ttk.Button(buttons,text='Refresh',command=refresh).pack(side='left')
        ttk.Button(buttons,text='Close',command=win.destroy).pack(side='right')
        refresh(); win.grab_set()

    def maybe_checkpoint(self):
        if not self.cp_pct or not self.scanned:return
        if hasattr(self,'root') and self.preload.get() and worker_count(self.workers.get()) and not self.preload_paused and not getattr(self,'index_error',''):return
        slot, delta = divmod(self.scanned, self.cp_step)
        # One checkpoint per fixed byte interval, in its first half only.
        # Unsafe boundaries may be skipped, never pushed against the next slot.
        if slot<self.cp_next or delta*2>=self.cp_step:return
        if self.filter.state!='text' or self.decoder.getstate()[0]:return
        if any(int(p.stem)//self.cp_step==slot for p in self.cp_dir.glob('*.cp') if p.stem.isdigit()):
            self.cp_next=slot+1; return
        self.cp_next=slot+1
        try:
            state=freeze_state(self.screen.__dict__)
            data=zlib.compress(pickle.dumps((state,self.decoder.getstate(),self.stream.use_utf8, self.frame_base+getattr(self,'index_frame_count',len(self.frames))-1),protocol=4),1)
            self.cp_dir.mkdir(parents=True,exist_ok=True,mode=0o700)
            meta=self.cp_dir/'owner.json'; mt=meta.with_suffix(f'.{os.getpid()}.tmp'); mt.write_text(json.dumps({'path':self.path,'params':self.active_params},ensure_ascii=False),encoding='utf-8'); os.replace(mt,meta)
            path=self.cp_dir/(str(self.scanned)+'.cp'); tmp=path.with_suffix(f'.{os.getpid()}.tmp'); tmp.write_bytes(data); os.replace(tmp,path)
            # Hard limit for persistent checkpoint data, per log/settings combination.
            files=sorted(self.cp_dir.glob('*.cp'),key=lambda p:p.stat().st_mtime)
            size=sum(p.stat().st_size for p in files)
            while size>16*1024*1024 and files:
                p=files.pop(0); size-=p.stat().st_size; p.unlink()
        except Exception as e:
            self.cp_error=str(e)
            if hasattr(self,'status'):self.status.set('Checkpoint: '+str(e))
            else:
                print('Checkpoint: '+str(e),file=sys.stderr)
                if getattr(self,'index_only',False):raise
        self.last_cache_measure=-100
    def seek_checkpoint(self,target):
        choices=[]
        if self.cp_pct:
            choices=sorted(((int(p.stem),p) for p in self.cp_dir.glob('*.cp') if p.stem.isdigit() and int(p.stem)<=target),reverse=True)
        start=0; restored=None
        for offset,path in choices:
            if target>=self.scanned and offset<=self.scanned:break
            try:
                payload=CheckpointReader(io.BytesIO(zlib.decompress(path.read_bytes()))).load()
                if len(payload)!=4 or type(payload[3]) is not int or payload[3]<1:continue
                state,decoder,utf8,number=payload
                restored=(thaw_state(state,self.screen.columns,self.screen.lines),decoder,utf8,number); start=offset; break
            except Exception:continue
        if restored is None and target>=self.positions[0]:return
        c,r=int(self.active_params['cols']),int(self.active_params['rows']); self.screen=Terminal(c,r); self.filter=Filter(); self.decoder=codecs.getincrementaldecoder(self.active_params['enc'])(errors='replace')
        if restored:
            self.screen.__dict__.update(restored[0]); self.decoder.setstate(restored[1])
        self.stream=pyte.Stream(self.screen); self.stream.use_utf8=restored[2] if restored else not self.active_params['graphics']
        self.source.seek(start); self.anchor_slot=start//ANCHOR_STRIDE-1; self.tokens=self.token_stream(); self.scanned=start; self.eof=False; self.cp_next=start//self.cp_step+1; self.last_vim_frame=start
        self.frame_base=restored[3] if restored else 1
        self.cache.close(); self.cache=tempfile.TemporaryFile(dir=DATA_DIR); self.cache_shared=False; self.frames=[]; self.positions=[]; self.prev=None; self.index=0
        self.lines_cache=[row_data(self.screen.buffer[y],c) for y in range(r)]; self.first_render=True; self.append_frame(start,self.lines_cache)

    def token_stream(self):
        start=self.source.tell(); end=getattr(self,"replay_end",self.total)
        if start>=end:return
        with mmap.mmap(self.source.fileno(),0,access=mmap.ACCESS_READ) as data:
            pos=start
            for boundary,force,regular in replay_boundaries(data,start,end,self.block_size):
                while pos<boundary:
                    stop=min(boundary,pos+READ_CHUNK); block=data[pos:stop]; pos=stop
                    text=self.filter.feed(self.decoder.decode(block))
                    # No snapshot until a semantic or periodic boundary.
                    yield pos,text,(force and pos==boundary) or (pos==end and end<self.total),regular and pos==boundary
                if boundary==start and force:yield boundary,'',True,False
            if end==self.total:
                tail=self.filter.feed(self.decoder.decode(b'',final=True),final=True)
                if tail:yield end,tail,True,True
    def append_frame(self,pos,text):
        self.ensure_writable_cache()
        encoded,self.encoded_rows=encode_screen_rows(text,getattr(self,'encoded_rows',[])); raw=zlib.compress(encoded,1); self.cache.seek(0,2); off=self.cache.tell(); self.cache.write(raw)
        self.frames.append((pos,off,len(raw))); self.positions.append(pos); self.prev=list(text)
    def advance(self):
        if self.extend_ready():return True
        try: pos,token,force,regular=next(self.tokens)
        except StopIteration: self.eof=True; self.scanned=getattr(self,'replay_end',self.total); return False
        self.scanned=pos; self.stream.feed(token)
        if not force and not regular:return True
        hidden=self.active_params.get('vim') and self.screen.main_state is not None and getattr(self.screen.cursor,'hidden',False) and pos<self.total
        if hidden and not force and pos-getattr(self,'last_vim_frame',0)<65536:return True
        self.last_vim_frame=pos
        if self.screen.dirty or self.first_render:
            index_rows=getattr(self,'index_rows',None)
            if index_rows is not None:
                if index_rows.update(self.screen,self.first_render):self.index_frame_count+=1
            else:
                if len(self.lines_cache)!=self.screen.lines or self.first_render:
                    self.lines_cache=[[] for _ in range(self.screen.lines)]; dirty=range(self.screen.lines)
                else:dirty=self.screen.dirty
                for y in dirty:
                    if 0<=y<self.screen.lines:
                        self.lines_cache[y]=row_data(self.screen.buffer[y],self.screen.columns)
                if self.lines_cache!=self.prev:self.append_frame(pos,self.lines_cache)
            self.screen.dirty.clear(); self.first_render=False
        if (force or regular) and self.filter.state=='text' and not self.decoder.getstate()[0]:
            # Checkpoints can be written at any accepted semantic/periodic boundary.
            # Temporary anchors still follow the periodic cadence.
            if regular and getattr(self,'anchor_folder',None) and pos and pos//ANCHOR_STRIDE>getattr(self,'anchor_slot',-1):
                self.anchor_slot=pos//ANCHOR_STRIDE
                try:store_anchor(self.anchor_folder,pos,self.screen,self.decoder,self.stream,self.frame_base+len(self.frames)-1)
                except Exception:pass
            self.maybe_checkpoint()
        return True
    def ready_bytes(self):
        ranges=list(getattr(self,'parallel_ready',{}))
        if self.frames:ranges.append((self.positions[0],self.scanned))
        return covered_bytes(ranges,self.total)

    def background_details(self):
        total=max(1,self.total); report=getattr(self,'index_progress',{}); done=getattr(self,'index_done',False)
        indexed=self.total if done else int(report.get('offset',0))
        running=len(getattr(self,'parallel_running',{})); index=int(getattr(self,'index_proc',None) is not None)
        ready=self.ready_bytes(); lines=[f'Ready cache: {ready:,} / {self.total:,} B ({ready/total:.1%})',
            f'Checkpoint index: {indexed:,} / {self.total:,} B ({indexed/total:.1%}) | {len(getattr(self,"checkpoint_offsets",[]))} points',
            f'Workers: {running+index}/{worker_count(self.workers.get())} (index {index}, frames {running}) | ready ranges: {len(getattr(self,"parallel_ready",{}))} | errors: {len(getattr(self,"parallel_failed",{}))}']
        retries=getattr(self,'parallel_retry_counts',{}); due=getattr(self,'parallel_retry_due',{})
        if retries:lines.append(f'Retries: {len(due)} pending; up to 2 automatic retries per segment.')
        if report.get('rate') is not None:lines.append(f'Index: {format_rate(report["rate"])} | last report {max(0,time.time()-report.get("time",time.time())):.1f} s ago')
        for (start,end),r in sorted(getattr(self,'parallel_progress',{}).items()):
            off=r.get('offset',start); lines.append(f'Frames {start/total:.1%}-{end/total:.1%}: {(off-start)/max(1,end-start):.1%} | {format_rate(r.get("rate",0))} | report {max(0,time.time()-r.get("time",time.time())):.1f} s ago')
        for (start,end),detail in sorted(getattr(self,'parallel_failure_details',{}).items()):
            job=(start,end); attempt=retries.get(job,0)
            state=(f'automatic retry {attempt}/2' if attempt else 'manual retry') if job in due or job in getattr(self,'parallel_running',{}) else 'manual retry required'
            lines.append(f'Segment error {start/total:.1%}-{end/total:.1%} ({state}): {detail}')
        return '\n'.join(lines)

    def update_background_label(self):
        if not self.path or not self.total:self.background_label.set('Background: -'); return
        ready=self.ready_bytes()/self.total; report=getattr(self,'index_progress',{}); indexed=1. if getattr(self,'index_done',False) else report.get('offset',0)/self.total
        running=len(getattr(self,'parallel_running',{}))+int(getattr(self,'index_proc',None) is not None)
        if not self.preload.get():label='Background: off'
        elif self.preload_paused:label='Background: paused'
        elif getattr(self,'index_error',''):label=f'Background: index error | ready {ready:.0%}'
        elif getattr(self,'parallel_failed',set())-set(getattr(self,'parallel_retry_due',{})):label=f'Background: error | ready {ready:.0%}'
        elif getattr(self,'parallel_retry_due',{}) or any(j in getattr(self,'parallel_retry_counts',{}) for j in getattr(self,'parallel_running',{})):label=f'Background: retrying | ready {ready:.0%}'
        elif ready>=1:label='Background: ready 100%'
        elif not worker_count(self.workers.get()):label=f'Background: {ready:.1%}'
        else:
            label=(f'Index {indexed:.1%} | ' if self.cp_pct else '')+f'Cache {ready:.1%} | {running} workers'
            stamps=[report.get('time',0) or getattr(self,'index_started',0)+time.time()-time.monotonic()] if getattr(self,'index_proc',None) is not None else []
            for j in getattr(self,'parallel_running',{}):
                stamps.append(getattr(self,'parallel_progress',{}).get(j,{}).get('time',0) or getattr(self,'worker_started',{}).get(j,time.monotonic())+time.time()-time.monotonic())
            if stamps and time.time()-max(stamps)>10:label+=' | no progress >10s'
        self.background_label.set(label)

    def poll(self):
        self.update_cache_label(); self.update_background_label(); self.play_button.configure(image=self.icons['pause' if self.playing else 'play']); self.root.after(150,self.poll)
    def styled_frame(self,i):
        _,off,size=self.frames[i]; self.cache.seek(off); return json.loads(zlib.decompress(self.cache.read(size)))
    def frame(self,i):
        return '\n'.join(''.join(t for t,_ in row).rstrip() for row in self.styled_frame(i))
    def tag(self,style):
        style=tuple(style)
        if style not in self.tags:
            fg,bg,bold,italic,underline,reverse,strike=style
            fg,bg=self.style_colors(style)
            key=(bold,italic,underline,strike)
            if key not in self.fonts:
                font=tkfont.Font(root=self.root,font=self.base_font); configure_cell_style(font,self.base_font,*key); self.fonts[key]=font
            name='style'+str(len(self.tags)); self.text.tag_configure(name,foreground=fg,background=bg,font=self.fonts[key]); self.tags[style]=name
        return self.tags[style]
    def update_frame_counter(self):
        if getattr(self,'busy',False) and getattr(self,'job',(None,))[0]=='fast-search':return
        if getattr(self,'busy',False) and getattr(self,'job',(None,))[0]=='search':
            self.show_search_progress(); return
        if getattr(self,'busy',False) and getattr(self,'job',(None,))[0]=='byte':
            target=self.job[1]; self.pos.configure(text=f'Loading position: {min(1,self.scanned/max(1,target)):.1%} | {human_size(self.scanned)} / {human_size(target)}'); return
        if getattr(self,'busy',False) and getattr(self,'job',(None,))[0]=='fine':
            self.pos.configure(text=f'Rebuilding emulator: {min(1,self.fine_replay.offset/max(1,self.fine_target)):.1%} | {human_size(self.fine_replay.offset)} / {human_size(self.fine_target)}'); return
        if getattr(self,'fine_offset',None) is not None:
            offset=self.fine_offset; self.pos.configure(text=f'Byte {offset:,} / {self.total:,} | {offset/max(1,self.total):.2%}'); return
        base=self.frame_base
        last=max([base+len(self.frames)-1]+[v[0]['base']+len(v[0]['frames'])-1 for v in getattr(self,'parallel_ready',{}).values()])
        label=f'Frame {base+self.index:,} / {last:,}'
        self.pos.configure(text=label+f' | {self.positions[self.index]/max(1,self.total):.2%}')
    def show(self,i):
        if not self.frames:return
        self.fine_rows=None; self.fine_offset=None
        self.index=max(0,min(i,len(self.frames)-1)); self.updating=True; self.slider.set(self.positions[self.index]); self.updating=False
        self.update_frame_counter(); self.draw_markers(); self.render_rows(self.styled_frame(self.index))
    def render_rows(self,rows):
        x=self.text.xview()[0]; yview=self.text.yview()[0]
        if self.reset_view: x=yview=0; self.reset_view=False
        self.text.configure(state='normal'); self.text.delete('1.0','end'); 
        for y,row in enumerate(rows):
            if y:self.text.insert('end','\n')
            args=[]
            for text,style in row: args.extend((text,(self.tag(style),)))
            if args:self.text.insert('end',*args)
        self.text.tag_raise('hit'); self.text.tag_raise('sel'); term=self.query.get()
        if term:
            # Do not evaluate potentially expensive regexes on every redraw.
            # Literal highlights respect case sensitivity; regex highlights are
            # intentionally omitted (the search still navigates to the match).
            if not self.search_regex.get():
                pos='1.0'
                while True:
                    hit=self.text.search(term,pos,stopindex='end',nocase=not self.search_case.get())
                    if not hit:break
                    pos=f'{hit}+{len(term)}c'; self.text.tag_add('hit',hit,pos)
        self.text.configure(state='disabled'); self.text.xview_moveto(x); self.text.yview_moveto(yview)
    def request(self,kind,target):
        if self.busy or not self.frames:return
        if kind=='byte':self.marker_bar.drag_offset=target; self.marker_bar.paint_playhead()
        if kind=='index' and getattr(self,'fine_offset',None) is not None:
            kind,target='step',(self.fine_offset,target-self.index)
        position=target if kind=='byte' else target[0] if kind=='step' else getattr(self,'search_start',self.search_origin) if kind=='search' else None
        if position is not None:
            if position<self.positions[0] or position>self.scanned:
                if not self.activate_ready(position): self.seek_checkpoint(position)
        self.busy=True; self.cancel.clear(); self.job=(kind,target); self.search_cursor=self.index; self.inside=False; self.last_seek_recheck=0
        self.root.after(1,self.work)

    def mark_searched(self,offset):
        lo,hi=self.search_range
        self.search_range=(min(lo,offset),max(hi,offset))

    def search_details(self):
        lo,hi=self.search_range; total=max(1,self.total)
        return f'Range: {lo/total:.2%} - {hi/total:.2%} ({lo:,} - {hi:,} B); checked {self.search_count:,} frames.'

    def show_search_progress(self):
        lo,hi=self.search_range; total=max(1,self.total)
        self.pos.configure(text=f'Searching: {lo/total:.1%} - {hi/total:.1%} | {self.search_count:,} frames')
        self.search_summary='Search in progress. '+self.search_details()+f' Analysis: {self.scanned/total:.2%}.'
        self.draw_markers()

    def search_one(self,term,direction):
        # Return (finished, matching frame). Continue across checkpoint
        # boundaries when searching backwards, never claim an unscanned range.
        if not self.search_initialized:
            start=getattr(self,'search_start',self.search_origin)
            if self.scanned<start and not self.eof:
                self.advance(); return False,None
            i=max(0,bisect.bisect_right(self.positions,start)-1)
            if self.search_fresh:
                self.search_cursor=i-direction; self.inside=False
            else:
                self.search_cursor=i; self.inside=bool(term.search(self.frame(i))) if hasattr(term,'search') else term in self.frame(i).casefold()
                self.mark_searched(self.positions[i]); self.search_count+=1
            self.search_initialized=True
        if self.search_boundary is not None:
            if self.scanned<self.search_boundary and not self.eof:
                self.advance(); return False,None
            # The checkpoint's own snapshot was already searched.
            self.search_cursor=bisect.bisect_left(self.positions,self.search_boundary)
            self.search_boundary=None
        i=self.search_cursor+direction
        if i<0:
            if self.positions[0]>0:
                self.search_boundary=self.positions[0]
                self.seek_checkpoint(self.search_boundary-1)
                return False,None
            self.mark_searched(0); return True,None
        if i>=len(self.frames):
            if self.eof:
                self.mark_searched(self.total); return True,None
            self.advance(); return False,None
        self.search_cursor=i; self.mark_searched(self.positions[i]); self.search_count+=1
        match=bool(term.search(self.frame(i))) if hasattr(term,'search') else term in self.frame(i).casefold()
        if match and not self.inside:return True,i
        if not match:self.inside=False
        return False,None

    def finish_search(self,result,cancelled):
        if cancelled:summary='Search cancelled. '
        elif result is None:summary='No match for '+('text' if self.search_fresh else 'next occurrence')+' in the searched range. '
        else:summary='Text found. '
        self.search_summary=summary+self.search_details()+' Search covers saved screen states.'
        self.status.set(self.search_summary)
        if result is not None:self.show(result)
        else:
            # Keep the original display on no match/cancel, even if backward
            # search has switched to a different cache segment. Do not make
            # a cancelled search wait for another full emulation.
            pos=self.search_origin; i=bisect.bisect_left(self.positions,pos)
            if not self.search_origin_fine and i<len(self.positions) and self.positions[i]==pos:
                self.show(i)
            else:
                self.fine_offset=pos; self.fine_rows=self.search_origin_rows
                self.slider.set(pos); self.render_rows(self.fine_rows); self.update_frame_counter()
        self.draw_markers()
        if result is None and not cancelled:
            messagebox.showinfo('Search',self.search_summary,parent=self.root)
        self.search_origin_rows=None

    def work(self):
        deadline=time.monotonic()+0.025; kind,target=self.job; result=None; done=False
        try:
            # Keep long seeks opportunistic; never skip any range in screen search.
            if kind=='byte' and not self.cancel.is_set() and target>self.scanned+262144 and time.monotonic()-getattr(self,'last_seek_recheck',0)>.25:
                self.last_seek_recheck=time.monotonic()
                if not self.activate_ready(target):self.seek_checkpoint(target)
            while time.monotonic()<deadline and not self.cancel.is_set():
                if kind=='step':
                    offset,n=target
                    if self.scanned<offset and not self.eof:self.advance(); continue
                    i=max(0,bisect.bisect_right(self.positions,offset)-1)
                    j=i+n+(1 if n<0 and self.positions[i]<offset else 0)
                    if j<0 and self.positions[0]>0:
                        boundary=self.positions[0]; remaining=-j
                        self.seek_checkpoint(max(0,boundary-1)); kind,target='back',(boundary,remaining)
                    else:kind,target='index',max(0,j)
                    self.job=(kind,target); continue
                if kind=='index':
                    if target<len(self.frames) or self.eof: result=min(target,len(self.frames)-1); done=True; break
                    self.advance()
                elif kind=='back':
                    boundary,remaining=target
                    if self.scanned>=boundary or self.eof:
                        j=bisect.bisect_left(self.positions,boundary)-remaining
                        if j<0 and self.positions[0]>0:
                            self.seek_checkpoint(self.positions[0]-1); continue
                        result=max(0,j); done=True; break
                    self.advance()
                elif kind=='byte':
                    if target<=self.scanned or self.eof: result=max(0,bisect.bisect_right(self.positions,target)-1); done=True; break
                    self.advance()
                elif kind=='search':
                    done,result=self.search_one(*target)
                    if done:break
                else:raise ValueError('Unknown replay job')
            cancelled=self.cancel.is_set()
            if cancelled: done=True; self.playing=False
            if done:
                self.busy=False; self.marker_bar.drag_offset=None
                if kind=='search':
                    self.finish_search(result,cancelled); return
                if result is not None:self.show(result)
                elif not cancelled:self.show(self.index)
                else:self.marker_bar.paint_playhead()
                if self.resume_view:
                    self.text.xview_moveto(self.resume_view[0]); self.text.yview_moveto(self.resume_view[1]); self.resume_view=None
                self.status.set(('Cancelled. ' if cancelled else '')+f'Processed {self.scanned/max(1,self.total):.1%} of log; {len(self.frames):,} frames cached.'+(' | Checkpoint: '+self.cp_error if self.cp_error else ''))
                if self.playing:
                    if self.eof and self.index>=len(self.frames)-1:self.playing=False
                    else:self.schedule_play()
            else:
                if kind=='search':self.show_search_progress()
                else:
                    self.status.set(f'On-demand analysis: {self.scanned/max(1,self.total):.1%}; {len(self.frames):,} frames.')
                    if kind=='byte':self.pos.configure(text=f'Loading position: {min(1,self.scanned/max(1,target)):.1%} | {human_size(self.scanned)} / {human_size(target)}'); self.draw_markers()
                self.root.after(1,self.work)
        except Exception as e:
            self.busy=False; self.playing=False; self.marker_bar.drag_offset=None; self.marker_bar.paint_playhead()
            if kind=='search':
                self.search_summary='Search error: '+str(e)+' '+self.search_details()
                self.fine_offset=self.search_origin; self.fine_rows=self.search_origin_rows; self.search_origin_rows=None
                self.slider.set(self.fine_offset); self.render_rows(self.fine_rows); self.update_frame_counter()
            messagebox.showerror('Error',str(e),parent=self.root)
    def jump(self,n):
        if not self.busy and self.frames:
            self.playing=False
            if self.fine_offset is not None:self.request('step',(self.fine_offset,n))
            elif self.index+n<0 and self.positions[0]>0:
                boundary=self.positions[0]; remaining=-(self.index+n); self.seek_checkpoint(max(0,boundary-1)); self.request('back', (boundary,remaining))
            else:self.request('index',max(0,self.index+n))
    def toggle(self):
        if not self.frames:return
        self.playing=not self.playing
        if self.playing:
            self.preload_paused=False; self.play_clock=time.monotonic(); self.play_fraction=0.0
            if not self.busy:self.schedule_play()
    def schedule_play(self):
        if self.play_timer is None and self.playing:
            self.play_timer=self.root.after(25,self.tick)
    def tick(self):
        self.play_timer=None
        if not self.playing:return
        if self.busy:return
        now=time.monotonic(); speed=max(1,int(self.speed.get())); elapsed=now-self.play_clock
        self.play_clock=now; self.play_fraction=min(self.play_fraction+elapsed*speed,max(1,speed/2))
        count=min(int(self.play_fraction),max(1,speed//4))
        if not count:self.schedule_play(); return
        self.play_fraction-=count
        if not self.step_units(count,playing=True):self.playing=False
    def search(self,direction,fresh=False,entire=False):
        term=self.query.get()
        if self.busy or not self.frames or not term:return
        self.playing=False
        try:term=compile_search(term,self.search_regex.get(),self.search_case.get(),None if self.search_mode.get()=='screen' else self.active_params['enc'])
        except (re.error,UnicodeError,LookupError,ValueError,OverflowError) as e:messagebox.showerror('Search',str(e),parent=self.root); return
        if self.search_mode.get()!='screen':self.start_fast_search(direction,fresh,entire); return
        self.playing=False; self.search_origin=self.visible_offset(); self.search_origin_fine=self.fine_offset is not None
        self.search_origin_rows=self.fine_rows if self.search_origin_fine else self.styled_frame(self.index)
        self.search_start=(0 if direction>0 else self.total) if entire else self.search_origin
        self.search_range=(self.search_start,self.search_start); self.search_count=0; self.search_fresh=fresh
        self.search_initialized=False; self.search_boundary=None
        self.request('search',(term,direction)); self.show_search_progress()
    def copy(self):
        if self.frames:self.copy_text(self.visible_text())
    def save(self):
        if not self.frames:return
        path=filedialog.asksaveasfilename(initialdir=os.getcwd(),defaultextension='.txt',filetypes=[('Text','*.txt')]);
        if path:
            try:
                with open(path,'w',encoding='utf-8') as f:f.write(self.visible_text()+'\n')
                self.status.set('Screen saved.')
            except OSError as e:messagebox.showerror('Error',str(e))

def validate_segment_meta(meta,job,file_size):
    start,end=job
    frames=meta['frames']
    if meta['end']!=end or type(meta['base']) is not int or meta['base']<1 or not frames or frames[0][0]!=start:
        raise ValueError(f'Invalid segment index: range={start}-{end}, meta_end={meta.get("end")}, base={meta.get("base")}, frames={len(frames)}')
    prev_pos=start; prev_end=0
    for i,entry in enumerate(frames):
        if not isinstance(entry,(tuple,list)) or len(entry)!=3 or any(type(v) is not int for v in entry):
            raise ValueError(f'Invalid cached frame #{i}: malformed index entry')
        pos,off,size=entry
        if not prev_pos<=pos<=end:reason='log offset out of order or outside segment'
        elif off<prev_end:reason='overlapping or backwards cache offset'
        elif size<=0:reason='nonpositive compressed size'
        elif off+size>file_size:reason='cache file shorter than frame index'
        else:
            prev_pos=pos; prev_end=off+size; continue
        raise ValueError(f'Invalid cached frame #{i}: {reason}; pos={pos}, prev_pos={prev_pos}, off={off}, size={size}, prev_end={prev_end}, file_size={file_size}, range={start}-{end}')


def read_checkpoint(path):
    payload=CheckpointReader(io.BytesIO(zlib.decompress(path.read_bytes()))).load()
    if len(payload)!=4 or type(payload[3]) is not int or payload[3]<1:raise ValueError('Invalid checkpoint')
    return payload


def index_worker(args):
    a=App.__new__(App); a.path=args['path']; a.active_params=args['params']; a.total=args['total']; base=Path(args['base']); cp=Path(args['cp_dir']); progress=base.with_suffix('.progress.json')
    start=0; a.index_only=True; a.index_frame_count=1; a.frame_base=1
    st=os.stat(a.path)
    if [st.st_size,st.st_mtime_ns]!=args['signature']:raise ValueError('Log changed')
    c,r=int(a.active_params['cols']),int(a.active_params['rows']); a.screen=Terminal(c,r); a.decoder=codecs.getincrementaldecoder(a.active_params['enc'])(errors='replace'); a.filter=Filter(); utf8=not a.active_params['graphics']
    for offset,path in sorted(safe_anchor_files(cp,a.total),reverse=True):
        try:
            state,dec,utf8_saved,number=read_checkpoint(path)
            if (state['columns'],state['lines'])!=(c,r):continue
            a.screen.__dict__.update(thaw_state(state,c,r)); a.decoder.setstate(dec); utf8=utf8_saved; a.frame_base=number; start=offset; break
        except Exception:continue
    a.stream=pyte.Stream(a.screen); a.stream.use_utf8=utf8; a.block_size=int(a.active_params['batch']); a.cp_pct=int(args['cp_pct']); a.cp_step=int(args['cp_step']); a.cp_dir=cp; a.cp_next=start//a.cp_step+1; a.cp_error=None; a.anchor_folder=None; a.frames=[]; a.positions=[]; a.prev=None; a.scanned=start; a.eof=False; a.last_vim_frame=start; a.first_render=True
    def count_frame(pos,rows):
        a.index_frame_count+=1; a.prev=list(rows)
    # Initial frame already counted in the checkpoint (or frame 1 at offset 0).
    a.append_frame=count_frame
    reference=args.get('reference_index',os.environ.get('TLR_REFERENCE_INDEX')=='1')
    if reference:
        a.lines_cache=[row_data(a.screen.buffer[y],c) for y in range(r)]; a.prev=list(a.lines_cache)
    else:a.index_rows=IndexRows(a.screen)
    began=time.monotonic(); last=0
    def report(done=False):
        write_progress(progress,{'offset':a.scanned,'start':start,'end':a.total,'frame':a.frame_base+a.index_frame_count-1,'rate':(a.scanned-start)/max(.001,time.monotonic()-began),'time':time.time(),'done':done})
    report()
    with open(a.path,'rb') as a.source:
        a.source.seek(start); a.tokens=a.token_stream()
        while not a.eof:
            a.advance()
            if time.monotonic()-last>=.25:
                report(); last=time.monotonic()
        a.tokens.close()
    st=os.stat(a.path)
    if [st.st_size,st.st_mtime_ns]!=args['signature']:raise ValueError('Log changed')
    report(True)


def segment_worker(args):
    a=App.__new__(App); a.path=args['path']; a.active_params=args['params']; a.total=args['total']; start,end=args['start'],args['end']; a.replay_end=end; base=Path(args['base']); cp=Path(args['cp_dir'])
    st=os.stat(a.path)
    if [st.st_size,st.st_mtime_ns]!=args['signature']:raise ValueError('Log changed')
    c,r=int(a.active_params['cols']),int(a.active_params['rows']); a.screen=Terminal(c,r); a.decoder=codecs.getincrementaldecoder(a.active_params['enc'])(errors='replace'); a.filter=Filter(); a.frame_base=1
    expected=None; end_data=None
    if end<a.total:
        end_data=(cp/(str(end)+'.cp')).read_bytes(); expected=CheckpointReader(io.BytesIO(zlib.decompress(end_data))).load()
        if len(expected)!=4 or type(expected[3]) is not int or expected[3]<1:raise ValueError('Invalid end checkpoint')
    if start:
        state,dec,utf8,a.frame_base=read_checkpoint(cp/(str(start)+'.cp'))
        a.screen.__dict__.update(thaw_state(state,c,r)); a.decoder.setstate(dec)
    else:utf8=not a.active_params['graphics']
    a.stream=pyte.Stream(a.screen); a.stream.use_utf8=utf8; a.block_size=int(a.active_params['batch']); a.cp_pct=int(args.get('cp_pct',0)) if end==a.total else 0; a.cp_dir=cp; a.cp_step=int(args.get('cp_step',max(1,a.block_size))); a.cp_next=start//a.cp_step+1; a.cp_error=None; a.anchor_folder=Path(args['anchor_folder']) if args.get('anchor_folder') else None; a.anchor_slot=start//ANCHOR_STRIDE-1; a.frames=[]; a.positions=[]; a.prev=None; a.scanned=start; a.eof=False; a.last_vim_frame=start; a.first_render=True
    with open(a.path,'rb') as a.source, open(base.with_suffix('.bin.part'),'w+b') as a.cache:
        a.source.seek(start); a.tokens=a.token_stream(); a.lines_cache=[row_data(a.screen.buffer[y],c) for y in range(r)]; a.append_frame(start,a.lines_cache)
        progress=base.with_suffix('.progress.json'); began=time.monotonic(); last=0
        def report(done=False):
            write_progress(progress,{'offset':a.scanned,'start':start,'end':end,'rate':(a.scanned-start)/max(.001,time.monotonic()-began),'time':time.time(),'done':done})
        report()
        while not a.eof and (a.scanned<end or end==a.total):
            a.advance()
            if time.monotonic()-last>=.25:
                report(); last=time.monotonic()
        a.tokens.close(); report()
        if end<a.total:
            if a.scanned!=end or a.frame_base+len(a.frames)-1!=expected[3]:raise ValueError('Checkpoint frame mismatch')
            expected_screen=Terminal(c,r); expected_screen.__dict__.update(thaw_state(expected[0],c,r))
            if [row_data(expected_screen.buffer[y],c) for y in range(r)]!=a.prev:raise ValueError('Checkpoint screen mismatch')
    st=os.stat(a.path)
    if [st.st_size,st.st_mtime_ns]!=args['signature']:raise ValueError('Log changed')
    if end_data is not None:base.with_suffix('.end').write_bytes(end_data)
    meta={'base':a.frame_base,'end':end,'frames':a.frames}
    with base.with_suffix('.bin.part').open('rb') as f:file_size=f.seek(0,2)
    validate_segment_meta(meta,(start,end),file_size)
    os.replace(base.with_suffix('.bin.part'),base.with_suffix('.bin'))
    tmp=base.with_suffix('.tmp'); tmp.write_text(json.dumps(meta),encoding='utf-8'); os.replace(tmp,base.with_suffix('.json'))
    report(True)

if __name__=='__main__':
    if len(sys.argv)>2 and sys.argv[1] in ('--segment-worker','--index-worker'):
        args=json.loads(sys.argv[2])
        if sys.argv[1]=='--index-worker':
            try:index_worker(args)
            except Exception as e:
                write_progress(Path(args['base']).with_suffix('.progress.json'),{'error':str(e),'time':time.time()}); raise
        else:
            try:segment_worker(args)
            except Exception as e:
                write_progress(Path(args['base']).with_suffix('.progress.json'),{'error':str(e),'time':time.time()}); raise
        sys.exit(0)
    root=tk.Tk(); app=App(root)
    if len(sys.argv)>1:
        root.wait_visibility()
        root.after_idle(lambda:app.open(sys.argv[1]))
    root.mainloop()
