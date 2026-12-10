import json
from pathlib import Path
import send2trash
import subprocess
from concurrent.futures import ThreadPoolExecutor

# check how backend Output should look like
"""
TEMPLATE = {
    "app_name": "app",
    "total_size_mb": 0.0,
    "folders": [
        # all dictionaries for each XDG folder found
        {
            "target_dir": "/home/user/.config/app",
             "dir_size_mb": 0.0,
             "files": [
                 {"path": "/home/user/.config/app/config", "size_kb": 14.5}
                ]
            }
    ]
}
"""
# format helper funtion
def format_size(size_in_bytes: int) -> str:
    if size_in_bytes < 1024:
        return f"{size_in_bytes} B"
    elif size_in_bytes < 1024 * 1024:
        return f"{round(size_in_bytes / 1024, 2)} KB"
    elif size_in_bytes < 1024 * 1024 * 1024:
        return f"{round(size_in_bytes / (1024 * 1024), 2)} MB"
    else:
        return f"{round(size_in_bytes / (1024 * 1024 * 1024), 2)} GB"

# to find the XDG folders for app, inclduding weird ones like app, apprc, app.conf
def map_xdg_paths(app_name: str) -> list[Path]:
    #/home/localusername
    home = Path.home()

    base_dirs = [
        home / ".config",
        home / ".local" / "share",
        home / ".cache"
    ]
    
    found_paths = []
    for base in base_dirs:
        if not base.exists():
            continue
        for item in base.iterdir():
            name = item.name.lower()
            target = app_name.lower()
            
            # guideline for matches:
            # app, apprc, app.conf, app.ini, app-server, app_data
            if name == target or \
               name == f"{target}rc" or \
               name.startswith(f"{target}.") or \
               name.startswith(f"{target}-") or \
               name.startswith(f"{target}_"):
                
                found_paths.append(item)
                
    return found_paths

# check if folder exists, calc folder size and retunrs a dictionary of the contents
def inspect_folder_tree(target_path: Path) -> dict | None:
    if not target_path.exists():
        return None
        
    path_data = {
        "target_path": str(target_path),
        "is_directory": target_path.is_dir(),
        "size_str": "0 B",
        "raw_bytes": 0, 
        "files": []
    }
    
    total_bytes = 0

    # .rglob to rec find file size
    if target_path.is_file():
        try:
            file_size = target_path.stat().st_size
            total_bytes += file_size
            path_data["files"].append({
                "path": str(target_path),
                "size_str": format_size(file_size)
            })
        except PermissionError:
            pass 
    else:
        for item in target_path.rglob('*'):
            if item.is_file(): 
                try:
                    file_size = item.stat().st_size
                    total_bytes += file_size
                    path_data["files"].append({
                        "path": str(item),
                        "size_str": format_size(file_size)
                    })
                except PermissionError:
                    pass
            
    path_data["size_str"] = format_size(total_bytes)
    path_data["raw_bytes"] = total_bytes
    return path_data

# main function to return data for gui
def scan_app_leftovers(app_name: str) -> dict:
    final_data = {
        "app_name": app_name,
        "total_size_str": "0 B", 
        "paths": [] 
    }
    
    total_app_bytes = 0
    paths_to_check = map_xdg_paths(app_name)
    
    for path in paths_to_check:
        path_info = inspect_folder_tree(path)
        
        if path_info:
            final_data["paths"].append(path_info)
            total_app_bytes += path_info["raw_bytes"]
            
    # return with helper fnc
    final_data["total_size_str"] = format_size(total_app_bytes)
    return final_data

# move to trash, returns summary of succes and fail to gui
def move_to_trash(paths_to_delete: list) -> dict:
    results = {
        "success": [],
        "failed": []
    }
    
    for path in paths_to_delete:
        p = Path(path) if isinstance(path, str) else path
        
        if not p.exists():
            results["failed"].append({"path": str(p), "reason": "File already gone"})
            continue
            
        try:
            send2trash.send2trash(p)
            results["success"].append(str(p))
        except Exception as e:
            results["failed"].append({"path": str(p), "reason": str(e)})
        
    return results

# dnf remove via polkit, returns dictionary with termial output and succes status
def remove_rpm_package(app_name: str) -> dict:
    # sudo dnf remove -y app_name
    command = ["pkexec", "dnf", "remove", "-y", app_name]
    
    try:
        result = subprocess.run(command, capture_output=True, text=True)
        
        # 0 means it worked
        if result.returncode == 0:
            return {
                "success": True, 
                "message": f"Successfully removed {app_name}.", 
                "details": result.stdout
            }
        else:
            # user clicks cancle or DNF fails
            return {
                "success": False, 
                "message": "Uninstallation failed or was cancelled.", 
                "details": result.stderr
            }
            
    except FileNotFoundError:
        return {"success": False, "message": "Polkit (pkexec) is not installed.", "details": ""}
    except Exception as e:
        return {"success": False, "message": "An unexpected error occurred.", "details": str(e)}

# ----------------------------------------------------
# fast package catalog (used by the GUI)
# ----------------------------------------------------
DESKTOP_DIRS = [
    Path("/usr/share/applications"),
    Path("/usr/local/share/applications"),
]

# packages hidden from the list (same filter as before)
def _is_hidden_package(name: str) -> bool:
    return (name.startswith("lib")
            or name.endswith("-libs")
            or name.endswith("-devel")
            or name.endswith("-common"))

# read only what we need from a .desktop file: returns None for entries that
# are not real, visible applications
def _read_desktop_entry(path: Path) -> dict | None:
    name = icon = None
    in_entry = False
    try:
        with open(path, encoding="utf-8", errors="ignore") as f:
            for line in f:
                line = line.strip()
                if line.startswith("["):
                    if in_entry:
                        break  # end of [Desktop Entry], ignore actions
                    in_entry = (line == "[Desktop Entry]")
                    continue
                if not in_entry or "=" not in line:
                    continue
                key, _, value = line.partition("=")
                if key == "NoDisplay" and value.lower() == "true":
                    return None
                if key == "Hidden" and value.lower() == "true":
                    return None
                if key == "Type" and value != "Application":
                    return None
                if key == "Name" and name is None:
                    name = value
                elif key == "Icon" and icon is None:
                    icon = value
    except OSError:
        return None
    return {"name": name, "icon": icon}

def _list_installed_names() -> list[str]:
    result = subprocess.run(
        ["rpm", "-qa", "--queryformat", "%{NAME}\n"],
        capture_output=True, text=True,
    )
    if result.returncode != 0:
        return []
    return result.stdout.splitlines()

# ask rpm who owns a single file; returns the package name or None
def _owner_of(path: Path) -> str | None:
    try:
        r = subprocess.run(
            ["rpm", "-qf", "--queryformat", "%{NAME}\n", str(path)],
            capture_output=True, text=True,
        )
    except OSError:
        return None
    if r.returncode != 0:
        return None  # not owned by any package
    lines = r.stdout.splitlines()
    return lines[0] if lines else None

# map desktop files -> owning package
def _map_desktop_files_to_packages(files: list[Path]) -> dict[str, dict]:
    if not files:
        return {}

    owners: list[str | None] = []
    try:
        # fast path: ONE rpm call for all files. rpm prints one line per owned
        # file, but nothing on stdout for unowned files (its error goes to
        # stderr), so the pairing is only valid if the counts match exactly.
        r = subprocess.run(
            ["rpm", "-qf", "--queryformat", "%{NAME}\n"] + [str(f) for f in files],
            capture_output=True, text=True,
        )
        lines = r.stdout.splitlines()
        if r.returncode == 0 and len(lines) == len(files):
            owners = list(lines)
    except OSError:
        return {}

    if not owners:
        # slow-but-correct path: one query per file, run in parallel
        with ThreadPoolExecutor(max_workers=16) as pool:
            owners = list(pool.map(_owner_of, files))

    apps: dict[str, dict] = {}
    for desktop_file, pkg in zip(files, owners):
        if not pkg:
            continue
        entry = _read_desktop_entry(desktop_file)
        if entry is None:
            continue
        # keep the first entry that has an icon for this package
        if pkg not in apps or (not apps[pkg]["icon"] and entry["icon"]):
            apps[pkg] = entry
    return apps

# returns {"apps": {pkg: {"name", "icon"}}, "others": [pkg, ...]}
# "apps" = packages that ship a visible launcher (like Discover would show)
def get_package_catalog() -> dict:
    try:
        desktop_files = []
        for d in DESKTOP_DIRS:
            if d.is_dir():
                desktop_files.extend(sorted(d.glob("*.desktop")))

        # run both rpm queries at the same time
        with ThreadPoolExecutor(max_workers=2) as pool:
            names_future = pool.submit(_list_installed_names)
            apps_future = pool.submit(_map_desktop_files_to_packages, desktop_files)
            names = names_future.result()
            apps = apps_future.result()

        all_names = set(names)
        # a package with a launcher is always shown, even if its name is "lib..."
        apps = {pkg: info for pkg, info in apps.items() if pkg in all_names}
        others = sorted(n for n in all_names
                        if n not in apps and not _is_hidden_package(n))
        return {"apps": dict(sorted(apps.items())), "others": others}
    except Exception:
        return {"apps": {}, "others": []}

# fetch installed packages (flat list, kept for compatibility)
def get_installed_packages() -> list:
    catalog = get_package_catalog()
    return sorted(set(catalog["apps"]) | set(catalog["others"]))

# ====================================================
# TESTING BLOCK | Will be removed but works for now!!!
# ====================================================
if __name__ == "__main__":
    # test different apps
    test_app = "openttd" 
    
    print(f" Scanning system for '{test_app}' leftovers")
    
    results = scan_app_leftovers(test_app)
    
    print(json.dumps(results, indent=4))