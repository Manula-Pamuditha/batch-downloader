hi!
this is a simple python script i made because i was frustrated with FDM.
its a very simple and lightweight script that currently only works with F---Fast links.

### tutorial
 
### Windows:
1. grab the batch_downloader.py file and the python interpreter for windows
2. run:
```powershell
pip install curl_cffi
```
3. grab a set of links from the F---Fast filehoster and put them into a links.txt inside
   the same folder as the python script
4. run the script using:
```powershell
python batch_downloader.py -w 8
```
5. wait for the downloads to finish!

### Linux / macOS:
additional macOS step: run "brew install python"

1. grab the batch_downloader.py file and make sure you have python 3.10+ installed
2. run:
```bash
pip3 install curl_cffi
```
*(if your Linux distro blocks global pip installs, run it inside a venv or use 'curl' which is already pre-installed on most systems)*
3. execute the script using:
```bash
python3 batch_downloader.py -w 8
```
4. wait for the downloads to finish!

support for more filehosters coming soon!
