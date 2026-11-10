from pathlib import Path

def pick_folder(promptStr = None):
    dir = ""
    if promptStr:
        dir = input(promptStr)
    else:
        dir = input("Enter path to desired folder: ")
    path = Path(dir)

    if not path.exists():
        raise FileExistsError
    elif not path.is_dir:
        raise NotADirectoryError
    else:
        return path
    
def pick_file(promptStr = None):
    file = ""
    if promptStr:
        file = input(promptStr)
    else:
        file = input("Enter path to desired file: ")
    path = Path(file)
    if not path.exists():
        raise FileExistsError
    elif not path.is_file:
        raise IsADirectoryError
    else:
        return path


