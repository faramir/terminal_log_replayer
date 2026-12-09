"""Exact lazy index comparison tests."""
from collections import namedtuple
from pathlib import Path
import random
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from test_v30_timeline import app

Char = namedtuple('Char','data fg bg bold italics underscore reverse strikethrough blink',defaults=('default','default',False,False,False,False,False,False))
class Row(dict):
    def __init__(self,default=Char(' ')):
        super().__init__();self.default=default
    def __missing__(self,x):return self.default

def screen(cols=18,rows=6):
    return SimpleNamespace(columns=cols,lines=rows,buffer={y:Row() for y in range(rows)},dirty=set(range(rows)))

class IndexTests(unittest.TestCase):
    def test_explicit_blank_and_invisible_attributes(self):
        s=screen();i=app.IndexRows(s)
        s.buffer[0][0]=Char(' ');s.buffer[1][1]=Char(' ',blink=True)
        self.assertFalse(i.update(s))
        s.buffer[0][0]=Char('X');self.assertTrue(i.update(s))
        s.buffer[0][0]=Char('X',fg='red');self.assertTrue(i.update(s))
        self.assertFalse(i.update(s))
    def test_all_dirty_rows_preserved_after_first_difference(self):
        s=screen();i=app.IndexRows(s)
        for y in range(s.lines):s.buffer[y][0]=Char(str(y))
        self.assertTrue(i.update(s));self.assertFalse(i.update(s))
        s.buffer[5][0]=Char('Z');self.assertTrue(i.update(s));self.assertFalse(i.update(s))
    def test_randomized_equivalence(self):
        rng=random.Random(301);s=screen();i=app.IndexRows(s)
        previous=[app.row_data(s.buffer[y],s.columns) for y in range(s.lines)]
        for n in range(1200):
            dirty=set(rng.sample(range(s.lines),rng.randrange(s.lines+1)));s.dirty=dirty
            full=n%31==0
            if n%97==0:
                s=screen(rng.randrange(10,30),rng.randrange(5,12));dirty=s.dirty;full=True
            for y in dirty:
                line=s.buffer[y]
                if rng.randrange(8)==0:line.clear()
                if rng.randrange(8)==0:line.default=Char(' ',fg=rng.choice(['default','red']),blink=bool(rng.randrange(2)))
                for _ in range(rng.randrange(8)):
                    line[rng.randrange(-1,s.columns+2)]=Char(rng.choice([' ','','a','界','e\u0301']),fg=rng.choice(['default','red','green']),bold=bool(rng.randrange(2)),blink=bool(rng.randrange(2)))
            current=list(previous) if len(previous)==s.lines and not full else [[] for _ in range(s.lines)]
            for y in (range(s.lines) if full or len(previous)!=s.lines else dirty):current[y]=app.row_data(s.buffer[y],s.columns)
            self.assertEqual(i.update(s,full),current!=previous,f'boundary {n}')
            previous=current
    def test_unchanged_rows_do_not_render(self):
        s=screen();i=app.IndexRows(s)
        with patch.object(app,'row_data',wraps=app.row_data) as f:
            self.assertFalse(i.update(s,True));f.assert_not_called()
            for y in s.buffer:s.buffer[y][0]=Char('X')
            self.assertTrue(i.update(s));self.assertEqual(f.call_count,2)
@unittest.skipUnless(hasattr(app.pyte,'Stream'),'real pyte not installed')
class NativeIndexTests(unittest.TestCase):
    def test_real_screen_boundaries(self):
        s=app.Terminal(40,8);stream=app.pyte.Stream(s);i=app.IndexRows(s)
        previous=[app.row_data(s.buffer[y],s.columns) for y in range(s.lines)]
        commands=['hello\r\n','\x1b[31mred','\x1b[0m','\x1b[2J','\x1b[H','\x1b[?1049h','wide: 界 e\u0301','\x1b[?1049l','\x1b[2;6r','\x1b[6;1H','\r\n','\x1b[M','\x1b[L','\x1b[?5h','\x1b[?5l','\x1b[?3h','\x1b[?3l']
        for token in commands*10:
            stream.feed(token)
            full=len(previous)!=s.lines
            current=[[] for _ in range(s.lines)] if full else list(previous)
            for y in range(s.lines) if full else s.dirty:
                if 0<=y<s.lines:current[y]=app.row_data(s.buffer[y],s.columns)
            self.assertEqual(i.update(s),current!=previous,repr(token))
            previous=current;s.dirty.clear()
    def test_real_workers_and_reference_checkpoints(self):
        from benchmark_index import run_index
        with tempfile.TemporaryDirectory() as d:
            d=Path(d);log=d/'synthetic.log';log.write_bytes((b'abc\r\n\x1b[31mRed\x1b[0m\x1b[2J\x1b[H\x1b[?1049hvim\x1b[?1049l\x1b[?25h')*180)
            params={'cols':'40','rows':'8','enc':'utf-8','batch':'256','graphics':True,'auto_geometry':False,'vim':False}
            a=run_index(log,params,10,d/'fast',False);b=run_index(log,params,10,d/'ref',True)
            self.assertEqual(a['frame'],b['frame']);self.assertEqual(a['checkpoints'],b['checkpoints'])
if __name__=='__main__':unittest.main()
