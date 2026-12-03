import codecs
import hashlib
import pickle
import io
from pathlib import Path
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
import tkinter as tk
from tkinter import ttk, filedialog, messagebox, simpledialog
try:
    import pyte
except ImportError:
    root = tk.Tk(); root.withdraw()
    messagebox.showerror('Brak biblioteki', 'Uruchom: python -m pip install pyte')
    raise SystemExit(1)

# Keep terminal control sequences intact, and split normal text at line breaks.
TOKENS = re.compile(r'\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[P^_].*?\x1b\\|\x1b[ -/]*[@-~]|[^\x1b\r\n\b\t\x07]+|.', re.S)

# Strip terminal queries and string controls that pyte does not fully support.
# Retain partial sequences across input blocks.
class Filter:
    # Streaming control-string filter. Never retain arbitrary malformed input.
    def __init__(self):
        self.state = 'text'
        self.pending = ''
    def feed(self, text, final=False):
        out = []
        for ch in text:
            if self.state == 'text':
                if ch == '\x1b': self.state = 'esc'; self.pending = ch
                else: out.append(ch)
            elif self.state in ('string', 'string_esc'):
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
    for x in range(columns):
        c=line[x]; style=(c.fg,c.bg,c.bold,c.italics,c.underscore,c.reverse,c.strikethrough)
        if style!=prev and parts:
            runs.append((''.join(parts),prev)); parts=[]
        parts.append(c.data); prev=style
    if parts: runs.append((''.join(parts),prev))
    return runs

PALETTE={'black':'#000000','red':'#bb0000','green':'#00bb00','brown':'#bbbb00','yellow':'#bbbb00','blue':'#5555ff','magenta':'#bb00bb','cyan':'#00bbbb','white':'#dddddd','brightblack':'#777777','brightred':'#ff5555','brightgreen':'#55ff55','brightyellow':'#ffff55','brightblue':'#8888ff','brightmagenta':'#ff55ff','brightcyan':'#55ffff','brightwhite':'#ffffff'}
def color(value,default):
    if value in PALETTE:return PALETTE[value]
    if re.fullmatch(r'[0-9a-fA-F]{6}',value):return '#'+value
    return default

def detect_geometry(data):
    # Heuristic: inspect only the initial 1 MiB, without executing controls.
    # Vim paints unused rows with a tilde and spaces, often to the right edge.
    regions = [int(x) for x in re.findall(rb'\x1b\[1;(\d+)r', data) if 5 <= int(x) <= 200]
    widths = [len(x)+1 for x in re.findall(rb'~( {19,499})(?=\x1b\[)', data)]
    from collections import Counter
    width, count = Counter(widths).most_common(1)[0] if widths else (None, 0)
    coords = [(int(y),int(x)) for y,x in re.findall(rb'\x1b\[(\d+);(\d+)[Hf]',data)]
    max_col = max((x for y,x in coords),default=0)
    max_row = max((y for y,x in coords),default=0)
    rows = regions[0] if regions and max_row <= regions[0] else None
    # Do not claim that a cursor position alone identifies the screen width.
    cols = width if count >= 2 and width >= max_col else None
    return cols, rows

class App:
    def __init__(self, root):
        self.root = root; root.title('PuTTY / Vim - Color Replay v9'); root.geometry('1100x750')
        self.settings_path=os.path.join(os.path.expanduser('~'),'.putty-replay.json'); self.path=None
        try:
            with open(self.settings_path,encoding='utf-8') as f: self.settings=json.load(f)
        except (OSError,ValueError): self.settings={}
        self.settings.setdefault('files',{}); self.settings.setdefault('recent',[])
        self.frames = []; self.cache = None; self.source = None; self.eof = True; self.total = 0; self.scanned = 0; self.index = 0; self.playing = False; self.busy = False; self.q = queue.Queue(); self.cancel = threading.Event()
        top = ttk.Frame(root, padding=8); top.pack(fill='x')
        ttk.Button(top, text='Otworz log', command=self.open).pack(side='left')
        self.auto_geometry=tk.BooleanVar(value=True); self.cols = tk.StringVar(value='237'); self.rows = tk.StringVar(value='64'); self.enc = tk.StringVar(value='utf-8')
        for label, var, width in [('Kolumny',self.cols,6),('Wiersze',self.rows,6),('Kodowanie',self.enc,12)]:
            ttk.Label(top,text=label).pack(side='left',padx=(12,3)); ttk.Entry(top,textvariable=var,width=width).pack(side='left')
        ttk.Button(top,text='Zapisz ekran',command=self.save).pack(side='right'); ttk.Button(top,text='Kopiuj ekran',command=self.copy).pack(side='right',padx=5)
        controls=ttk.Frame(root,padding=(8,0)); controls.pack(fill='x')
        for label, action in [('<< 100',lambda:self.jump(-100)),('< 1',lambda:self.jump(-1)),('Play / Pause',self.toggle),('1 >',lambda:self.jump(1)),('100 >>',lambda:self.jump(100))]:
            ttk.Button(controls,text=label,command=action).pack(side='left',padx=2)
        self.speed=tk.StringVar(value='100'); ttk.Label(controls,text='Klatki/s').pack(side='left',padx=5); ttk.Combobox(controls,textvariable=self.speed,values=['1','2','5','10','25','50','100','250','500','1000','5000'],width=5,state='readonly').pack(side='left')
        self.batch=tk.StringVar(value='256'); self.graphics=tk.BooleanVar(value=True)
        ttk.Label(controls,text='B/klatke').pack(side='left',padx=4); ttk.Combobox(controls,textvariable=self.batch,values=['32','64','128','256','512','1024','4096','16384','65536'],width=5,state='readonly').pack(side='left')
        ttk.Checkbutton(top,text='DEC graphics',variable=self.graphics).pack(side='left',padx=5)
        ttk.Checkbutton(controls,text='Auto rozmiar',variable=self.auto_geometry).pack(side='left',padx=5)
        self.pos=ttk.Label(controls,text='0 / 0'); self.pos.pack(side='right')
        self.slider=ttk.Scale(root,from_=0,to=1,command=self.slide); self.slider.pack(fill='x',padx=10,pady=5); self.updating=False; self.slider.bind('<ButtonRelease-1>', self.seek_release)
        search=ttk.Frame(root,padding=8); search.pack(fill='x'); self.query=tk.StringVar(); ttk.Label(search,text='Szukaj tekstu:').pack(side='left'); e=ttk.Entry(search,textvariable=self.query); e.pack(side='left',fill='x',expand=True,padx=5); e.bind('<Return>',lambda _:self.search(1)); ttk.Button(search,text='Wstecz',command=lambda:self.search(-1)).pack(side='left'); ttk.Button(search,text='Dalej',command=lambda:self.search(1)).pack(side='left'); ttk.Button(search,text='Przerwij',command=self.cancel.set).pack(side='right')
        viewbar=ttk.Frame(root,padding=(8,0)); viewbar.pack(fill='x'); self.geometry_label=tk.StringVar(value='237 x 64'); ttk.Label(viewbar,textvariable=self.geometry_label).pack(side='left'); ttk.Button(viewbar,text='A-',command=lambda:self.zoom(-1)).pack(side='left',padx=5); ttk.Button(viewbar,text='A+',command=lambda:self.zoom(1)).pack(side='left'); ttk.Button(viewbar,text='Lewy gorny rog',command=self.home_view).pack(side='left',padx=5)
        pane=ttk.Frame(root); pane.pack(fill='both',expand=True,padx=8); self.text=tk.Text(pane,wrap='none',font=('DejaVu Sans Mono',10),background='#111827',foreground='#e5e7eb',insertbackground='white',undo=False); self.text.pack(side='left',fill='both',expand=True); sy=ttk.Scrollbar(pane,orient='vertical',command=self.text.yview); sy.pack(side='right',fill='y'); self.text.configure(yscrollcommand=sy.set); sx=ttk.Scrollbar(root,orient='horizontal',command=self.text.xview); sx.pack(fill='x',padx=8); self.text.configure(xscrollcommand=sx.set,state='disabled'); self.tags={}; self.fonts={}; self.base_font=tkfont.Font(font=self.text['font']); self.text.configure(font=self.base_font); self.font_size=10; self.reset_view=True; self.resume_view=None; self.text.tag_configure('hit',background='#fbbf24',foreground='black')
        self.status=tk.StringVar(value='Wybierz plik All session output. Ustaw oryginalny rozmiar terminala.'); ttk.Label(root,textvariable=self.status,padding=8).pack(fill='x'); root.after(80,self.poll)
        self.theme=tk.StringVar(value='Dark'); self.contrast=tk.BooleanVar(value=True); self.checkpoints=tk.StringVar(value='5'); self.vim=tk.BooleanVar(value=False)
        options=ttk.Frame(root,padding=(8,2)); options.pack(fill='x',before=pane)
        ttk.Label(options,text='Motyw').pack(side='left'); themebox=ttk.Combobox(options,textvariable=self.theme,values=list(THEMES),state='readonly',width=16); themebox.pack(side='left'); themebox.bind('<<ComboboxSelected>>',lambda e:self.apply_theme())
        ttk.Checkbutton(options,text='Kontrast',variable=self.contrast,command=self.apply_theme).pack(side='left',padx=6)
        ttk.Label(options,text='Checkpoint %').pack(side='left'); ttk.Combobox(options,textvariable=self.checkpoints,values=['0','1','2','5','10'],width=4,state='readonly').pack(side='left')
        ttk.Checkbutton(options,text='Vim (przy nastepnym otwarciu)',variable=self.vim).pack(side='left',padx=6)
        ttk.Button(options,text='Usun checkpointy',command=self.clear_checkpoints).pack(side='right')
        self.restore_preferences(); self.apply_theme()
        self.menu=tk.Menu(root); root.config(menu=self.menu)
        fm=tk.Menu(self.menu,tearoff=False); self.menu.add_cascade(label='Plik',menu=fm)
        fm.add_command(label='Otworz...',command=self.open,accelerator='Ctrl+O')
        self.recent_menu=tk.Menu(fm,tearoff=False); fm.add_cascade(label='Ostatnie pliki',menu=self.recent_menu)
        fm.add_command(label='Zamknij program',command=self.close)
        bm=tk.Menu(self.menu,tearoff=False); self.menu.add_cascade(label='Zakladki',menu=bm)
        bm.add_command(label='Dodaj zakladke...',command=self.add_bookmark,accelerator='Ctrl+B')
        bm.add_command(label='Zarzadzaj zakladkami...',command=self.bookmarks)
        root.bind('<Control-o>',lambda e:self.open()); root.bind('<Control-b>',lambda e:self.add_bookmark())
        root.protocol('WM_DELETE_WINDOW',self.close); self.refresh_recent()
        root.after(10000,self.autosave)
    def restore_preferences(self):
        for key in ('cols','rows','enc','batch','speed','graphics','auto_geometry','theme','contrast','checkpoints','vim'):
            if key in self.settings.get('prefs',{}): getattr(self,key).set(self.settings['prefs'][key])
        try:
            self.root.geometry(self.settings.get('geometry','1100x750'))
            self.zoom(int(self.settings.get('font_size',10))-self.font_size)
            if self.settings.get('window_state')=='zoomed': self.root.state('zoomed')
        except (ValueError,tk.TclError): pass
    def remember(self):
        self.settings['prefs']={k:getattr(self,k).get() for k in ('cols','rows','enc','batch','speed','graphics','auto_geometry','theme','contrast','checkpoints','vim')}
        self.settings['geometry']=self.root.geometry(); self.settings['window_state']=self.root.state(); self.settings['font_size']=self.font_size
        if self.path and self.frames and not self.busy:
            rec=self.settings['files'].setdefault(self.path,{})
            rec.update(offset=self.positions[self.index], view=[self.text.xview()[0],self.text.yview()[0]], params=self.active_params, signature=self.signature)
        try:
            tmp=self.settings_path+'.tmp'
            with open(tmp,'w',encoding='utf-8') as f: json.dump(self.settings,f,ensure_ascii=False,indent=2)
            os.replace(tmp,self.settings_path)
        except OSError as e: self.status.set('Nie zapisano ustawien: '+str(e))
    def autosave(self):
        self.remember(); self.root.after(10000,self.autosave)
    def close(self):
        self.remember(); self.root.destroy()
    def refresh_recent(self):
        self.recent_menu.delete(0,'end')
        for path in self.settings['recent']:
            self.recent_menu.add_command(label=path,command=lambda p=path:self.open(p))
    def add_bookmark(self):
        if not self.path or not self.frames or self.busy:return
        self.playing=False
        name=simpledialog.askstring('Zakladka','Nazwa:',parent=self.root)
        if not name or not name.strip():return
        self.settings['files'].setdefault(self.path,{}).setdefault('bookmarks',[]).append({'name':name.strip(),'offset':self.positions[self.index]})
        self.remember()
    def bookmarks(self):
        if not self.path or self.busy:return
        self.playing=False
        items=self.settings['files'].setdefault(self.path,{}).setdefault('bookmarks',[])
        win=tk.Toplevel(self.root); win.title('Zakladki'); win.geometry('600x300'); win.transient(self.root); win.grab_set()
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
                name=simpledialog.askstring('Zakladka','Nowa nazwa:',initialvalue=items[i]['name'],parent=win)
                if name and name.strip():items[i]['name']=name.strip(); refresh(); self.remember()
        def delete():
            i=selected()
            if i is not None:items.pop(i); refresh(); self.remember()
        bar=ttk.Frame(win); bar.pack(fill='x')
        for label,fn in [('Przejdz',go),('Zmien nazwe',rename),('Usun',delete)]:ttk.Button(bar,text=label,command=fn).pack(side='left')
        lb.bind('<Double-1>',lambda e:go()); refresh()
    def home_view(self):
        self.text.xview_moveto(0); self.text.yview_moveto(0)
    def zoom(self, delta):
        self.font_size=max(6,min(30,self.font_size+delta))
        self.base_font.configure(size=self.font_size)
        for font in self.fonts.values(): font.configure(size=self.font_size)
    def open(self,path=None):
        if self.busy:return
        if path is None: path=filedialog.askopenfilename(initialdir=os.getcwd(),filetypes=[('Logi','*.log *.txt'),('Wszystkie','*.*')])
        if not path:return
        path=os.path.abspath(path); self.remember()
        try:
            st=os.stat(path); signature=[st.st_size,st.st_mtime_ns]
        except OSError as e:messagebox.showerror('Plik',str(e));return
        rec=self.settings['files'].get(path,{})
        if rec.get('signature')!=signature: rec={}; self.settings['files'][path]=rec
        resume=rec.get('offset',0)
        if resume and not messagebox.askyesno('Wznowienie','Wrocic do ostatniej pozycji?'):resume=0
        for key,value in rec.get('params',{}).items():
            if key != 'vim':getattr(self,key).set(value)
        try:
            c,r=int(self.cols.get()),int(self.rows.get()); enc=self.enc.get(); codecs.lookup(enc)
            if self.auto_geometry.get():
                with open(path,'rb') as probe: dc,dr=detect_geometry(probe.read(1024*1024))
                c,r=dc or c,dr or r
                self.cols.set(str(c)); self.rows.set(str(r))
                self.geometry_label.set(f'{c} x {r} | auto: '+('kolumny ' if dc else '')+('wiersze' if dr else '')+('brak pewnych danych' if not (dc or dr) else ''))
            else: self.geometry_label.set(f'{c} x {r} | recznie')
            if not (10<=c<=500 and 5<=r<=200):raise ValueError('Rozmiar: 10-500 kolumn, 5-200 wierszy')
        except Exception as e:messagebox.showerror('Ustawienia',str(e));return
        self.playing=False; self.reset_view=True
        if self.source: self.source.close()
        if self.cache: self.cache.close()
        self.path=path; self.signature=signature; self.active_params={k:getattr(self,k).get() for k in ('cols','rows','enc','batch','graphics','auto_geometry','vim')}
        self.settings['recent']=[path]+[p for p in self.settings['recent'] if p!=path][:14]; self.refresh_recent()
        self.source=open(path,'rb'); self.cache=tempfile.TemporaryFile(); self.total=os.path.getsize(path)
        self.frames=[]; self.positions=[]; self.index=0; self.scanned=0; self.eof=False; self.prev=None
        self.screen=Terminal(c,r); self.filter=Filter(); self.stream=pyte.Stream(self.screen); self.stream.use_utf8=not self.graphics.get(); self.decoder=codecs.getincrementaldecoder(enc)(errors='replace')
        self.block_size=int(self.batch.get()); self.cp_init(); self.tokens=self.token_stream(); self.lines_cache=[[] for _ in range(r)]; self.first_render=True; self.play_clock=time.monotonic(); self.slider.configure(to=max(1,self.total)); self.append_frame(0,[row_data(self.screen.buffer[y],c) for y in range(r)]); self.show(0)
        self.status.set('Log otwarty. Analiza na zadanie.'); self.resume_view=rec.get('view') if resume else None
        self.request('byte',resume) if resume else self.request('index',1)
    def style_colors(self,style):
        fg,bg,*_=style; background,foreground,palette=THEMES.get(self.theme.get(),THEMES['Dark'])
        fg=palette.get(fg,color(fg,foreground)); bg=palette.get(bg,color(bg,background))
        if style[5]:fg,bg=bg,fg
        if self.contrast.get():fg=contrast_fg(fg,bg)
        return fg,bg
    def apply_theme(self):
        bg,fg,_=THEMES.get(self.theme.get(),THEMES['Dark']); self.text.configure(background=bg,foreground=fg,insertbackground=fg)
        for style,name in self.tags.items():
            fg,bg=self.style_colors(style); self.text.tag_configure(name,foreground=fg,background=bg)
    def cp_init(self):
        self.cp_root=Path.home()/'.cache'/'putty-replay-v9'
        key=json.dumps([self.path,self.signature,self.active_params,version('pyte')],sort_keys=True)
        self.cp_dir=self.cp_root/hashlib.sha256(key.encode()).hexdigest()
        self.cp_next=0; self.last_vim_frame=0; self.cp_error=None
    def clear_checkpoints(self):
        import shutil
        if messagebox.askyesno('Checkpointy','Usun wszystkie zapisane punkty kontrolne?'):
            shutil.rmtree(Path.home()/'.cache'/'putty-replay-v9',ignore_errors=True)
            self.status.set('Usunieto checkpointy. Zakladki pozostaly.')
    def maybe_checkpoint(self):
        pct=int(self.checkpoints.get())
        if not pct or self.scanned<self.cp_next or self.scanned==0:return
        interval=max(1,self.total*pct//100)
        if self.scanned<interval or self.filter.state!='text' or self.decoder.getstate()[0]:return
        self.cp_next=(self.scanned//interval+1)*interval
        try:
            state=freeze_state(self.screen.__dict__)
            data=zlib.compress(pickle.dumps((state,self.decoder.getstate(),self.stream.use_utf8),protocol=4),3)
            self.cp_dir.mkdir(parents=True,exist_ok=True,mode=0o700)
            path=self.cp_dir/(str(self.scanned)+'.cp'); tmp=path.with_suffix('.tmp'); tmp.write_bytes(data); os.replace(tmp,path)
            # Hard limit for persistent checkpoint data, per log/settings combination.
            files=sorted(self.cp_dir.glob('*.cp'),key=lambda p:p.stat().st_mtime)
            size=sum(p.stat().st_size for p in files)
            while size>16*1024*1024 and files:
                p=files.pop(0); size-=p.stat().st_size; p.unlink()
        except Exception as e:self.cp_error=str(e); self.status.set('Checkpoint: '+str(e))
    def seek_checkpoint(self,target):
        pct=int(self.checkpoints.get()); choices=[]
        if pct:
            choices=sorted(((int(p.stem),p) for p in self.cp_dir.glob('*.cp') if p.stem.isdigit() and int(p.stem)<=target),reverse=True)
        start=0; restored=None
        for offset,path in choices:
            if target>=self.scanned and offset<=self.scanned:break
            try:
                state,decoder,utf8=CheckpointReader(io.BytesIO(zlib.decompress(path.read_bytes()))).load()
                restored=(thaw_state(state,self.screen.columns,self.screen.lines),decoder,utf8); start=offset; break
            except Exception:continue
        if restored is None and target>=self.positions[0]:return
        c,r=int(self.active_params['cols']),int(self.active_params['rows']); self.screen=Terminal(c,r); self.filter=Filter(); self.decoder=codecs.getincrementaldecoder(self.active_params['enc'])(errors='replace')
        if restored:
            self.screen.__dict__.update(restored[0]); self.decoder.setstate(restored[1])
        self.stream=pyte.Stream(self.screen); self.stream.use_utf8=restored[2] if restored else not self.active_params['graphics']
        self.source.seek(start); self.tokens=self.token_stream(); self.scanned=start; self.eof=False; self.cp_next=start+1; self.last_vim_frame=start
        self.cache.close(); self.cache=tempfile.TemporaryFile(); self.frames=[]; self.positions=[]; self.prev=None; self.index=0
        self.lines_cache=[row_data(self.screen.buffer[y],c) for y in range(r)]; self.first_render=True; self.append_frame(start,self.lines_cache)

    def token_stream(self):
        # Decode incrementally and let pyte maintain its own parser state.
        offset=self.source.tell()
        while True:
            block=self.source.read(self.block_size)
            if not block: break
            offset+=len(block)
            yield offset,self.filter.feed(self.decoder.decode(block))
        tail=self.filter.feed(self.decoder.decode(b'',final=True),final=True)
        if tail: yield offset,tail
    def append_frame(self,pos,text):
        raw=zlib.compress(json.dumps(text,ensure_ascii=False,separators=(',',':')).encode('utf-8'),1); self.cache.seek(0,2); off=self.cache.tell(); self.cache.write(raw)
        self.frames.append((pos,off,len(raw))); self.positions.append(pos); self.prev=list(text)
    def advance(self):
        try: pos,token=next(self.tokens)
        except StopIteration: self.eof=True; self.scanned=self.total; return False
        self.scanned=pos; self.stream.feed(token)
        self.maybe_checkpoint()
        if self.active_params.get('vim') and self.screen.main_state is not None and getattr(self.screen.cursor,'hidden',False) and pos<self.total:
            # Keep dirty rows until a visible cursor or a bounded fallback.
            if pos-getattr(self,'last_vim_frame',0)<65536:return True
        self.last_vim_frame=pos
        if self.screen.dirty or self.first_render:
            if len(self.lines_cache)!=self.screen.lines or self.first_render:
                self.lines_cache=[[] for _ in range(self.screen.lines)]
                dirty=range(self.screen.lines)
            else:
                dirty=self.screen.dirty
            for y in dirty:
                if 0<=y<self.screen.lines:
                    line=self.screen.buffer[y]
                    self.lines_cache[y]=row_data(line,self.screen.columns)
            current=self.lines_cache
            if current!=self.prev: self.append_frame(pos,current)
            self.screen.dirty.clear(); self.first_render=False
        return True
    def poll(self):
        self.root.after(80,self.poll)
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
                font=tkfont.Font(font=self.text['font']); font.configure(weight='bold' if bold else 'normal',slant='italic' if italic else 'roman',underline=underline,overstrike=strike); self.fonts[key]=font
            name='style'+str(len(self.tags)); self.text.tag_configure(name,foreground=fg,background=bg,font=self.fonts[key]); self.tags[style]=name
        return self.tags[style]
    def show(self,i):
        if not self.frames:return
        self.index=max(0,min(i,len(self.frames)-1)); self.updating=True; self.slider.set(self.positions[self.index]); self.updating=False
        self.pos.configure(text=f'Klatka fragmentu {self.index+1:,} / {len(self.frames):,}'+(' (koniec)' if self.eof else ' (cache)')+f' | {self.positions[self.index]/max(1,self.total):.1%} logu')
        x=self.text.xview()[0]; yview=self.text.yview()[0]
        if self.reset_view: x=yview=0; self.reset_view=False
        self.text.configure(state='normal'); self.text.delete('1.0','end'); 
        for y,row in enumerate(self.styled_frame(self.index)):
            if y:self.text.insert('end','\n')
            args=[]
            for text,style in row: args.extend((text,(self.tag(style),)))
            if args:self.text.insert('end',*args)
        self.text.tag_raise('hit'); term=self.query.get()
        if term:
            pos='1.0'
            while True:
                hit=self.text.search(term,pos,stopindex='end',nocase=True)
                if not hit:break
                pos=f'{hit}+{len(term)}c'; self.text.tag_add('hit',hit,pos)
        self.text.configure(state='disabled'); self.text.xview_moveto(x); self.text.yview_moveto(yview)
    def slide(self,v):
        # Only seek on release, not for each mouse movement.
        pass
    def seek_release(self,event):
        if not self.frames or self.busy:return
        self.playing=False; target=int(self.slider.get()); self.request('byte',target)
    def request(self,kind,target):
        if self.busy or not self.frames:return
        if kind=='byte':
            if target<self.positions[0] or target>self.scanned: self.seek_checkpoint(target)
        self.busy=True; self.cancel.clear(); self.job=(kind,target); self.search_cursor=self.index; self.inside=False
        if kind=='search': self.inside=target[0] in self.frame(self.index).casefold()
        self.root.after(1,self.work)
    def work(self):
        import time
        deadline=time.monotonic()+0.025; kind,target=self.job; result=None; done=False
        try:
            while time.monotonic()<deadline and not self.cancel.is_set():
                if kind=='index':
                    if target<len(self.frames) or self.eof: result=min(target,len(self.frames)-1); done=True; break
                    self.advance()
                elif kind=='byte':
                    if target<=self.scanned or self.eof: result=max(0,bisect.bisect_right(self.positions,target)-1); done=True; break
                    self.advance()
                else:
                    term,direction=target; i=self.search_cursor+direction
                    if i<0 or (i>=len(self.frames) and self.eof): done=True; break
                    if i>=len(self.frames): self.advance(); continue
                    self.search_cursor=i; match=term in self.frame(i).casefold()
                    if match and not self.inside: result=i; done=True; break
                    if not match:self.inside=False
            if self.cancel.is_set(): done=True; self.playing=False
            if done:
                self.busy=False
                if result is not None:self.show(result)
                else:self.show(self.index)
                if self.resume_view:
                    self.text.xview_moveto(self.resume_view[0]); self.text.yview_moveto(self.resume_view[1]); self.resume_view=None
                self.status.set(('Przerwano. ' if self.cancel.is_set() else ('Nie znaleziono w aktualnym fragmencie; wczesniejszy fragment dostepny suwakiem. ' if self.positions[0]>0 else 'Nie znaleziono. ') if kind=='search' and result is None else '')+f'Przetworzono {self.scanned/max(1,self.total):.1%} logu; {len(self.frames):,} klatek w cache.'+(' | Checkpoint: '+self.cp_error if self.cp_error else ''))
                if self.playing:
                    if self.eof and self.index>=len(self.frames)-1:self.playing=False
                    else:self.root.after(1,self.tick)
            else:
                self.status.set(f'Analiza na zadanie: {self.scanned/max(1,self.total):.1%}; {len(self.frames):,} klatek.'); self.root.after(1,self.work)
        except Exception as e:
            self.busy=False; self.playing=False; messagebox.showerror('Blad',str(e))
    def jump(self,n):
        if not self.busy and self.frames:
            self.playing=False
            if self.index+n<0 and self.positions[0]>0: self.request('byte',max(0,self.positions[0]-max(1,-n)*self.block_size))
            else:self.request('index',max(0,self.index+n))
    def toggle(self):
        if not self.frames:return
        self.playing=not self.playing
        if self.playing:
            self.play_clock=time.monotonic()
            if not self.busy:self.tick()
    def tick(self):
        if self.playing and not self.busy:
            now=time.monotonic(); speed=int(self.speed.get()); elapsed=now-self.play_clock
            if elapsed<max(1/speed,1/30):
                self.root.after(max(1,int(1000*(max(1/speed,1/30)-elapsed))),self.tick); return
            count=max(1,int(elapsed*speed)); self.play_clock=now
            self.request('index',self.index+min(count, max(1,speed//5)))
    def search(self,direction):
        term=self.query.get().casefold()
        if self.busy or not self.frames or not term:return
        self.playing=False
        self.request('search',(term,direction))
    def copy(self):
        if self.frames:self.root.clipboard_clear(); self.root.clipboard_append(self.frame(self.index)); self.status.set('Skopiowano ekran.')
    def save(self):
        if not self.frames:return
        path=filedialog.asksaveasfilename(initialdir=os.getcwd(),defaultextension='.txt',filetypes=[('Tekst','*.txt')]);
        if path:
            try:
                with open(path,'w',encoding='utf-8') as f:f.write(self.frame(self.index)+'\n')
                self.status.set('Zapisano ekran.')
            except OSError as e:messagebox.showerror('Blad',str(e))

if __name__=='__main__':
    root=tk.Tk(); App(root); root.mainloop()
