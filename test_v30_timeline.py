"""GUI and settings tests. A stub is used only if pyte is unavailable.
These tests do not establish terminal emulation correctness.
Run with python -m unittest -v test_v30_timeline (xvfb-run on headless Linux).
"""
import importlib.util
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace, ModuleType
from unittest.mock import Mock, patch

if importlib.util.find_spec('pyte') is None:
    stub=ModuleType('pyte'); stub.Screen=type('Screen',(),{})
    with patch.dict(sys.modules,{'pyte':stub}):
        import putty_replay as app
else:
    import putty_replay as app

class SettingsTests(unittest.TestCase):
    def test_auto_workers(self):
        for cpu,n in [(1,1),(2,1),(8,7),(16,15),(128,64)]:
            with patch.object(app,'available_cpus',return_value=cpu):
                self.assertEqual(app.worker_count('Auto'),n)
    def test_manual_workers(self):
        for n in ('0','7','64'):self.assertEqual(app.worker_count(n),int(n))
        for n in ('','65','-1','1.5','x'):
            with self.assertRaises(ValueError):app.worker_count(n)
    def test_rates(self):
        self.assertEqual(app.format_rate(3),'3 B/s')
        self.assertEqual(app.format_rate(1024),'1.0 KiB/s')
        self.assertEqual(app.format_rate(1048576),'1.00 MiB/s')
    def test_parallel_plan_no_persistent_diagnostics(self):
        with tempfile.TemporaryDirectory() as d:
            data=Path(d); cp=data/'checkpoints';cp.mkdir()
            a=SimpleNamespace(path='example.log',total=1000,preload=SimpleNamespace(get=lambda:True),
                preload_paused=False,workers=SimpleNamespace(get=lambda:'4'),parallel_folder=None,
                cp_dir=cp,cp_pct=5,index_done=False,parallel_running={},parallel_ready={},parallel_failed=set())
            with patch.object(app,'DATA_DIR',data):app.App.parallel_plan(a)
            self.assertTrue(a.parallel_folder.is_dir())
            self.assertFalse((data/'diagnostics').exists())
            self.assertEqual(set(data.iterdir()),{cp,a.parallel_folder})

    def test_states(self):
        a=SimpleNamespace(total=1000,frames=[(0,0,1)],positions=[0],scanned=100,
            parallel_ready={(200,300):None},parallel_failed={(400,500)},parallel_retry_due={},
            parallel_running={(0,200):None,(500,800):None},parallel_retry_counts={},
            parallel_progress={(0,200):{'offset':160},(500,800):{'offset':600}})
        for offset,label in [(50,'Ready foreground'),(250,'Verified ready'),(450,'Failed segment'),(550,'Reported progress'),(750,'Awaiting render'),(900,'Not rendered')]:
            self.assertIn(label,app.timeline_state(a,offset))

class TimelineTests(unittest.TestCase):
    def setUp(self):
        try:self.root=app.tk.Tk()
        except app.tk.TclError:self.skipTest('No display')
        self.temp=tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        d=Path(self.temp.name)
        patches=patch.multiple(app,DATA_DIR=d/'data',CACHE_DIR=d/'data'/'checkpoints'); patches.start(); self.addCleanup(patches.stop)
        home=patch.object(app.Path,'home',return_value=d); home.start(); self.addCleanup(home.stop)
        self.a=app.App(self.root); self.addCleanup(self.root.destroy); self.root.update_idletasks()
        a=self.a; a.path='test.log';a.total=1000;a.scanned=100;a.frames=[(0,0,1)];a.positions=[0]
        a.parallel_ready={(300,500):None};a.parallel_running={(0,200):None};a.parallel_progress={(0,200):{'offset':160}}
        a.request=Mock();a.add_bookmark=Mock();a.edit_bookmark=Mock();a.draw_markers()
    def event(self,fraction,y=24):
        c=self.a.marker_bar
        return SimpleNamespace(widget=c,x=round(8+(c.winfo_width()-16)*fraction),y=y,x_root=100,y_root=100)
    def test_drag_and_redraw(self):
        a=self.a;c=a.marker_bar
        a.marker_click(self.event(.2));a.marker_drag(self.event(.7));target=c.get()
        a.request.assert_not_called();c.set(50);a.draw_markers();self.assertEqual(c.get(),target)
        a.marker_release(self.event(.7));a.request.assert_called_once_with('byte',target);self.assertIsNone(c.drag_offset)
    def test_double_click(self):
        a=self.a;e=self.event(.4);a.marker_click(e);a.marker_release(e);self.assertIsNotNone(a.marker_pending)
        a.marker_double(e);a.marker_release(e);self.assertIsNone(a.marker_pending);a.request.assert_not_called();a.add_bookmark.assert_called_once_with(a.axis_offset(e))
    def test_bookmark_flag(self):
        a=self.a;b={'name':'test','offset':500};a.settings['files'][a.path]={'bookmarks':[b]};a.draw_markers();a.marker_double(self.event(.5,6));a.edit_bookmark.assert_called_once_with(b)
    def test_hover_green_priority(self):
        a=self.a;a.marker_hover(self.event(.05));self.assertIn('Ready foreground',a.marker_tip_label.cget('text'))
        a.marker_hover(self.event(.13));self.assertIn('Reported progress',a.marker_tip_label.cget('text'));a.hide_tip()
    def test_legend(self):
        a=self.a;self.assertIs(a.slider,a.marker_bar);a.timeline_legend();self.root.update_idletasks()
        win=next(w for w in self.root.winfo_children() if isinstance(w,app.tk.Toplevel) and w.title()=='Timeline legend')
        def children(w):
            for x in w.winfo_children():yield x;yield from children(x)
        canvases=[x for x in children(win) if isinstance(x,app.tk.Canvas)];self.assertTrue(any(len(c.find_all())>=15 for c in canvases));win.destroy()
    def test_context_menu(self):
        a=self.a;menu=Mock()
        with patch.object(app.tk,'Menu',return_value=menu):a.marker_menu(self.event(.4))
        labels=[c.kwargs['label'] for c in menu.add_command.call_args_list]
        for label in ('Add bookmark...','Go here','Timeline legend...'):self.assertIn(label,labels)
    def test_settings_defaults_and_editable_fields(self):
        a=self.a;self.assertTrue(a.preload.get());self.assertEqual(a.workers.get(),'Auto');self.assertEqual(a.batch.get(),'32768')
        a.path=None;a.terminal_dialog();self.root.update_idletasks()
        win=next(w for w in self.root.winfo_children() if isinstance(w,app.tk.Toplevel))
        def children(w):
            for x in w.winfo_children():yield x;yield from children(x)
        combos=[x for x in children(win) if isinstance(x,app.ttk.Combobox)]
        interval=next(x for x in combos if '131072' in x.cget('values'));self.assertIn('65536',interval.cget('values'));
        worker=next(x for x in combos if 'Auto' in x.cget('values'));self.assertEqual(str(worker.cget('state')),'normal');worker.set('7')
        save=next(x for x in children(win) if isinstance(x,app.ttk.Button) and x.cget('text')=='Save');save.invoke();self.assertEqual(a.workers.get(),'7')
    def test_saved_preferences(self):
        a=self.a;a.settings['prefs']={'preload':False,'workers':'2','batch':'256'};a.restore_preferences();self.assertFalse(a.preload.get());self.assertEqual(a.workers.get(),'2');self.assertEqual(a.batch.get(),'256')

if __name__=='__main__':unittest.main()
