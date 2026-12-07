"""Generate ZIP+integrity manifests for the offline portable launcher."""
import argparse, hashlib, threading, os, zipfile, shutil
from pathlib import Path
guard=threading.Timer(25,lambda:os._exit(124));guard.daemon=True;guard.start()
p=argparse.ArgumentParser();p.add_argument('runtime',type=Path);p.add_argument('output',type=Path);a=p.parse_args()
a.output.mkdir(parents=True,exist_ok=True)
repo = Path(__file__).resolve().parents[1]
documents = (repo / 'README.md', repo / 'docs' / 'third-party-notices.txt')
for document in documents:
    shutil.copy2(document, a.runtime / document.name)
root_files = {'WJDRMuMuAssistant.exe', *(document.name for document in documents)}
# The desktop uses Qt Widgets/Network and image processing. These plugins
# are dynamically loaded for video, Qt Quick, PDF or virtual keyboards.
unused_qt = {
    'qt6pdf.dll', 'qt6qml.dll', 'qt6qmlmeta.dll', 'qt6qmlmodels.dll',
    'qt6qmlworkerscript.dll', 'qt6quick.dll', 'qt6virtualkeyboard.dll',
    'qpdf.dll', 'qtvirtualkeyboardplugin.dll',
}

def include(relative: Path) -> bool:
    if relative.parts[0] != '_internal':
        return relative.as_posix() in root_files
    module = relative.parts[1] if len(relative.parts) > 2 else ''
    name = relative.name.lower()
    if module == 'cv2' and name.startswith('opencv_videoio_ffmpeg'):
        return False
    if module == 'PySide6' and name in unused_qt:
        return False
    return True


files = sorted(path for path in a.runtime.rglob('*') if path.is_file() and include(path.relative_to(a.runtime)))
with zipfile.ZipFile(a.output/'payload.zip','w',zipfile.ZIP_DEFLATED,compresslevel=6) as archive:
    lines=[]
    for path in files:
        relative=path.relative_to(a.runtime).as_posix()
        archive.write(path,relative)
        lines.append(hashlib.sha256(path.read_bytes()).hexdigest().upper()+'\t'+relative)
(a.output/'files.sha256').write_text('\n'.join(lines),encoding='utf-8')
digest=hashlib.sha256((a.output/'payload.zip').read_bytes()).hexdigest().upper()
(a.output/'payload.sha256').write_text(digest,encoding='ascii')
print('payload',len(files),'files', (a.output/'payload.zip').stat().st_size,'bytes',digest)
guard.cancel()
