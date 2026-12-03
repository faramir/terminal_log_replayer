import codecs
import os
import re
import threading
import queue
import zlib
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
        self.root = root; root.title('PuTTY / Vim - odtwarzacz logow'); root.geometry('1100x750')
        self.frames = []; self.index = 0; self.playing = False; self.busy = False; self.q = queue.Queue(); self.cancel = threading.Event()
        top = ttk.Frame(root, padding=8); top.pack(fill='x')
        ttk.Button(top, text='Otworz log', command=self.open).pack(side='left')
        self.cols = tk.StringVar(value='80'); self.rows = tk.StringVar(value='24'); self.enc = tk.StringVar(value='utf-8')
        for label, var, width in [('Kolumny',self.cols,6),('Wiersze',self.rows,6),('Kodowanie',self.enc,12)]:
            ttk.Label(top,text=label).pack(side='left',padx=(12,3)); ttk.Entry(top,textvariable=var,width=width).pack(side='left')
        ttk.Button(top,text='Zapisz ekran',command=self.save).pack(side='right'); ttk.Button(top,text='Kopiuj ekran',command=self.copy).pack(side='right',padx=5)
        controls=ttk.Frame(root,padding=(8,0)); controls.pack(fill='x')
        for label, action in [('<< 100',lambda:self.jump(-100)),('< 1',lambda:self.jump(-1)),('Play / Pause',self.toggle),('1 >',lambda:self.jump(1)),('100 >>',lambda:self.jump(100))]:
            ttk.Button(controls,text=label,command=action).pack(side='left',padx=2)
        self.speed=tk.StringVar(value='10'); ttk.Label(controls,text='Klatki/s').pack(side='left',padx=5); ttk.Combobox(controls,textvariable=self.speed,values=['1','2','5','10','25','50','100'],width=5,state='readonly').pack(side='left')
        self.pos=ttk.Label(controls,text='0 / 0'); self.pos.pack(side='right')
        self.slider=ttk.Scale(root,from_=0,to=1,command=self.slide); self.slider.pack(fill='x',padx=10,pady=5); self.updating=False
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
        self.playing=False; self.busy=True; self.cancel.clear(); self.status.set('Analiza logu...'); threading.Thread(target=self.parse,args=(path,c,r,enc),daemon=True).start()
    def parse(self,path,c,r,enc):
        try:
            with open(path,'rb') as f: data=f.read()
            content=data.decode(enc,errors='replace'); screen=pyte.Screen(c,r); stream=pyte.Stream(screen); frames=[]; prev=None
            for i,m in enumerate(TOKENS.finditer(content)):
                if self.cancel.is_set():break
                stream.feed(m.group());
                if screen.dirty or prev is None:
                    current='\n'.join(line.rstrip() for line in screen.display)
                    if current!=prev:
                        frames.append((m.end(),zlib.compress(current.encode('utf-8'),1))); prev=current
                    screen.dirty.clear()
                if i%2000==0:self.q.put(('progress',f'Analiza: {m.end()/max(1,len(content)):.0%}, klatki: {len(frames):,}'))
            self.q.put(('loaded',(frames,os.path.basename(path),self.cancel.is_set())))
        except Exception as e:self.q.put(('error',str(e)))
    def poll(self):
        try:
            while True:
                kind,value=self.q.get_nowait()
                if kind=='progress':self.status.set(value)
                elif kind=='loaded':
                    self.frames,name,partial=value; self.busy=False; self.slider.configure(to=max(1,len(self.frames)-1)); self.show(0); self.status.set(f'{name}: {len(self.frames):,} klatek'+(' (analiza przerwana)' if partial else ''))
                elif kind=='found':
                    self.busy=False
                    if value is None:self.status.set('Nie znaleziono kolejnego wystapienia lub przerwano.')
                    else:self.show(value); self.status.set('Znaleziono tekst.')
                elif kind=='error':self.busy=False; self.status.set('Blad'); messagebox.showerror('Blad',value)
        except queue.Empty:pass
        self.root.after(80,self.poll)
    def frame(self,i):return zlib.decompress(self.frames[i][1]).decode('utf-8')
    def show(self,i):
        if not self.frames:return
        self.index=max(0,min(i,len(self.frames)-1)); self.updating=True; self.slider.set(self.index); self.updating=False
        self.pos.configure(text=f'{self.index+1:,} / {len(self.frames):,} | znak logu: {self.frames[self.index][0]:,}')
        self.text.configure(state='normal'); self.text.delete('1.0','end'); self.text.insert('1.0',self.frame(self.index)); term=self.query.get()
        if term:
            pos='1.0'
            while True:
                hit=self.text.search(term,pos,stopindex='end',nocase=True)
                if not hit:break
                pos=f'{hit}+{len(term)}c'; self.text.tag_add('hit',hit,pos)
        self.text.configure(state='disabled')
    def slide(self,v):
        if not self.updating and not self.busy:self.show(round(float(v)))
    def jump(self,n):
        if not self.busy:self.playing=False; self.show(self.index+n)
    def toggle(self):
        if self.busy or not self.frames:return
        self.playing=not self.playing
        if self.playing:self.tick()
    def tick(self):
        if not self.playing:return
        if self.index>=len(self.frames)-1:self.playing=False;return
        self.show(self.index+1); self.root.after(max(10,1000//int(self.speed.get())),self.tick)
    def search(self,direction):
        term=self.query.get().casefold()
        if self.busy or not self.frames or not term:return
        self.playing=False; self.busy=True; self.cancel.clear(); self.status.set('Wyszukiwanie...')
        def worker():
            try:
                # Skip consecutive frames that already contain the term, then find the next occurrence.
                inside=term in self.frame(self.index).casefold()
                for i in range(self.index+direction,len(self.frames) if direction>0 else -1,direction):
                    if self.cancel.is_set():break
                    match=term in self.frame(i).casefold()
                    if match and not inside:self.q.put(('found',i));return
                    if not match:inside=False
                self.q.put(('found',None))
            except Exception as e:self.q.put(('error',str(e)))
        threading.Thread(target=worker,daemon=True).start()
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
