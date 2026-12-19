import importlib.util, pathlib, tempfile, unittest
ROOT = pathlib.Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("srv", ROOT/"server.py")
srv = importlib.util.module_from_spec(spec); spec.loader.exec_module(srv)

class HostTokenTest(unittest.TestCase):
    def test_token_persists_across_restarts_and_rotates(self):
        with tempfile.TemporaryDirectory() as td:
            path = pathlib.Path(td)/".host-token"
            t1 = srv.load_or_create_host_token(path=path)
            t2 = srv.load_or_create_host_token(path=path)
            self.assertEqual(t1, t2)
            t3 = srv.load_or_create_host_token(rotate=True, path=path)
            self.assertNotEqual(t1, t3)
            self.assertEqual(srv.load_or_create_host_token(path=path), t3)
if __name__ == "__main__":
    unittest.main()
