import csv


def write_windows(path, windows):
    with open(path, "w", newline="", encoding="utf-8") as output:
        writer = csv.writer(output)
        writer.writerow(("room", "start", "end"))
        writer.writerows(windows)
