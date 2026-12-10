import os, runpy, sys  # Home Cloud doctor shim: runs ..\hubtool.py with the same arguments (addendum H1/H5)
sys.argv[0] = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "hubtool.py")
runpy.run_path(sys.argv[0], run_name="__main__")
