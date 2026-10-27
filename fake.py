import os
import time
import urllib.request
import uuid

LINKS = os.environ.get("LINKS", "http://127.0.0.1:8891/links")

while True:
    link = f"https://pulse.mirea.ru/lessons/visiting-logs/selfapprove?token={uuid.uuid4()}"
    res = urllib.request.urlopen(urllib.request.Request(LINKS, data=link.encode(), method="POST"))
    print(time.strftime("%H:%M:%S"), res.status, link, flush=True)
    time.sleep(5)
