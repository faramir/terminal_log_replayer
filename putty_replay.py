import codecs
import time
import os
import re
import threading
import queue
import zlib
import tempfile
import bisect
import tkinter as tk
from tkinter import ttk, filedialog, messagebox
try:
    import pyte
except ImportError:
    root = tk.Tk(); root.withdraw()
    messagebox.showerror('Brak biblioteki', 'Uruchom: python -m pip install pyte')
    raise SystemExit(1)

# Keep terminal control sequences intact, and split normal text at line breaks.
TOKENS = re.compile(r'\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[P^_].*?\x1b\\|\x1b[ -/]*[@-~]|[^\x1b\r\n\b\t\x07]+|.', re.S)

class App:
    def __init__(self, root):
        self.root = root; root.title('PuTTY / Vim - Fast Replay v3'); root.geometry('1100x750')
        self.frames = []; self.cache = None; self.source = None; self.eof = True; self.total = 0; self.scanned = 0; self.index = 0; self.playing = False; self.busy = False; self.q = queue.Queue(); self.cancel = threading.Event()
        top = ttk.Frame(root, padding=8); top.pack(fill='x')
        ttk.Button(top, text='Otworz log', command=self.open).pack(side='left')
        self.cols = tk.StringVar(value='80'); self.rows = tk.StringVar(value='24'); self.enc = tk.StringVar(value='utf-8')
        for label, var, width in [('Kolumny',self.cols,6),('Wiersze',self.rows,6),('Kodowanie',self.enc,12)]:
            ttk.Label(top,text=label).pack(side='left',padx=(12,3)); ttk.Entry(top,textvariable=var,width=width).pack(side='left')
        ttk.Button(top,text='Zapisz ekran',command=self.save).pack(side='right'); ttk.Button(top,text='Kopiuj ekran',command=self.copy).pack(side='right',padx=5)
        controls=ttk.Frame(root,padding=(8,0)); controls.pack(fill='x')
        for label, action in [('<< 100',lambda:self.jump(-100)),('< 1',lambda:self.jump(-1)),('Play / Pause',self.toggle),('1 >',lambda:self.jump(1)),('100 >>',lambda:self.jump(100))]:
            ttk.Button(controls,text=label,command=action).pack(side='left',padx=2)
        self.speed=tk.StringVar(value='100'); ttk.Label(controls,text='Klatki/s').pack(side='left',padx=5); ttk.Combobox(controls,textvariable=self.speed,values=['1','2','5','10','25','50','100','250','500','1000','5000'],width=5,state='readonly').pack(side='left')
        self.batch=tk.StringVar(value='256'); self.graphics=tk.BooleanVar(value=True)
        ttk.Label(controls,text='B/klatke').pack(side='left',padx=4); ttk.Combobox(controls,textvariable=self.batch,values=['32','64','128','256','512','1024','4096'],width=5,state='readonly').pack(side='left')
        ttk.Checkbutton(top,text='DEC graphics',variable=self.graphics).pack(side='left',padx=5)
        self.pos=ttk.Label(controls,text='0 / 0'); self.pos.pack(side='right')
        self.slider=ttk.Scale(root,from_=0,to=1,command=self.slide); self.slider.pack(fill='x',padx=10,pady=5); self.updating=False; self.slider.bind('<ButtonRelease-1>', self.seek_release)
        search=ttk.Frame(root,padding=8); search.pack(fill='x'); self.query=tk.StringVar(); ttk.Label(search,text='Szukaj tekstu:').pack(side='left'); e=ttk.Entry(search,textvariable=self.query); e.pack(side='left',fill='x',expand=True,padx=5); e.bind('<Return>',lambda _:self.search(1)); ttk.Button(search,text='Wstecz',command=lambda:self.search(-1)).pack(side='left'); ttk.Button(search,text='Dalej',command=lambda:self.search(1)).pack(side='left'); ttk.Button(search,text='Przerwij',command=self.cancel.set).pack(side='right')
        pane=ttk.Frame(root); pane.pack(fill='both',expand=True,padx=8); self.text=tk.Text(pane,wrap='none',font=('Consolas',12),background='#111827',foreground='#e5e7eb',insertbackground='white',undo=False); self.text.pack(side='left',fill='both',expand=True); sy=ttk.Scrollbar(pane,orient='vertical',command=self.text.yview); sy.pack(side='right',fill='y'); self.text.configure(yscrollcommand=sy.set); sx=ttk.Scrollbar(root,orient='horizontal',command=self.text.xview); sx.pack(fill='x',padx=8); self.text.configure(xscrollcommand=sx.set,state='disabled'); self.text.tag_configure('hit',background='#fbbf24',foreground='black')
        self.status=tk.StringVar(value='Wybierz plik All session output. Ustaw oryginalny rozmiar terminala.'); ttk.Label(root,textvariable=self.status,padding=8).pack(fill='x'); root.after(80,self.poll)
    def open(self):
        if self.busy:return
        path=filedialog.askopenfilename(filetypes=[('Logi','*.log *.txt'),('Wszystkie','*.*')]);
        if not path:return
        try:
            c,r=int(self.cols.get()),int(self.rows.get()); enc=self.enc.get(); codecs.lookup(enc)
            if not (10<=c<=500 and 5<=r<=200):raise ValueError('Rozmiar: 10-500 kolumn, 5-200 wierszy')
        except Exception as e:messagebox.showerror('Ustawienia',str(e));return
        self.playing=False
        if self.source: self.source.close()
        if self.cache: self.cache.close()
        self.source=open(path,'rb'); self.cache=tempfile.TemporaryFile(); self.total=os.path.getsize(path)
        self.frames=[]; self.positions=[]; self.index=0; self.scanned=0; self.eof=False; self.prev=None
        self.screen=pyte.Screen(c,r); self.stream=pyte.Stream(self.screen); self.stream.use_utf8=not self.graphics.get(); self.decoder=codecs.getincrementaldecoder(enc)(errors='replace')
        self.block_size=int(self.batch.get()); self.tokens=self.token_stream(); self.lines_cache=['']*r; self.first_render=True; self.play_clock=time.monotonic(); self.slider.configure(to=max(1,self.total)); self.append_frame(0,'\n'.join(self.screen.display)); self.show(0)
        self.status.set('Log otwarty. Analiza na zadanie.'); self.request('index',1)
    def token_stream(self):
        # Decode incrementally and let pyte maintain its own parser state.
        offset=0
        while True:
            block=self.source.read(self.block_size)
            if not block: break
            offset+=len(block)
            yield offset,self.decoder.decode(block)
        tail=self.decoder.decode(b'',final=True)
        if tail: yield offset,tail
    def append_frame(self,pos,text):
        raw=zlib.compress(text.encode('utf-8'),1); self.cache.seek(0,2); off=self.cache.tell(); self.cache.write(raw)
        self.frames.append((pos,off,len(raw))); self.positions.append(pos); self.prev=text
    def advance(self):
        try: pos,token=next(self.tokens)
        except StopIteration: self.eof=True; self.scanned=self.total; return False
        self.scanned=pos; self.stream.feed(token)
        if self.screen.dirty or self.first_render:
            if len(self.lines_cache)!=self.screen.lines or self.first_render:
                self.lines_cache=['']*self.screen.lines
                dirty=range(self.screen.lines)
            else:
                dirty=self.screen.dirty
            for y in dirty:
                if 0<=y<self.screen.lines:
                    line=self.screen.buffer[y]
                    self.lines_cache[y]=''.join(line[x].data for x in range(self.screen.columns)).rstrip()
            current='\n'.join(self.lines_cache)
            if current!=self.prev: self.append_frame(pos,current)
            self.screen.dirty.clear(); self.first_render=False
        return True
    def poll(self):
        self.root.after(80,self.poll)
    def frame(self,i):
        _,off,size=self.frames[i]; self.cache.seek(off); return zlib.decompress(self.cache.read(size)).decode('utf-8')
    def show(self,i):
        if not self.frames:return
        self.index=max(0,min(i,len(self.frames)-1)); self.updating=True; self.slider.set(self.positions[self.index]); self.updating=False
        self.pos.configure(text=f'Klatka {self.index+1:,} / {len(self.frames):,} | {self.positions[self.index]/max(1,self.total):.1%} logu')
        self.text.configure(state='normal'); self.text.delete('1.0','end'); self.text.insert('1.0',self.frame(self.index)); term=self.query.get()
        if term:
            pos='1.0'
            while True:
                hit=self.text.search(term,pos,stopindex='end',nocase=True)
                if not hit:break
                pos=f'{hit}+{len(term)}c'; self.text.tag_add('hit',hit,pos)
        self.text.configure(state='disabled')
    def slide(self,v):
        # Only seek on release, not for each mouse movement.
        pass
    def seek_release(self,event):
        if not self.frames or self.busy:return
        self.playing=False; target=int(self.slider.get()); self.request('byte',target)
    def request(self,kind,target):
        if self.busy or not self.frames:return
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
                self.status.set(('Przerwano. ' if self.cancel.is_set() else 'Nie znaleziono. ' if kind=='search' and result is None else '')+f'Przetworzono {self.scanned/max(1,self.total):.1%} logu; {len(self.frames):,} klatek w cache.')
                if self.playing:
                    if self.eof and self.index>=len(self.frames)-1:self.playing=False
                    else:self.root.after(1,self.tick)
            else:
                self.status.set(f'Analiza na zadanie: {self.scanned/max(1,self.total):.1%}; {len(self.frames):,} klatek.'); self.root.after(1,self.work)
        except Exception as e:
            self.busy=False; self.playing=False; messagebox.showerror('Blad',str(e))
    def jump(self,n):
        if not self.busy and self.frames:self.playing=False; self.request('index',max(0,self.index+n))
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
        self.playing=False; self.request('search',(term,direction))
    def copy(self):
        if self.frames:self.root.clipboard_clear(); self.root.clipboard_append(self.frame(self.index)); self.status.set('Skopiowano ekran.')
    def save(self):
        if not self.frames:return
        path=filedialog.asksaveasfilename(defaultextension='.txt',filetypes=[('Tekst','*.txt')]);
        if path:
            try:
                with open(path,'w',encoding='utf-8') as f:f.write(self.frame(self.index)+'\n')
                self.status.set('Zapisano ekran.')
            except OSError as e:messagebox.showerror('Blad',str(e))

if __name__=='__main__':
    root=tk.Tk(); App(root); root.mainloop()
