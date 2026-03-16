import requests
from bs4 import BeautifulSoup
import markdownify
import urllib.parse
import os
import concurrent.futures

MAIN_PAGE = 'https://wiki.lckfb.com/zh-hans/lushan-pi-k230/'
OUT_FILE = 'K230_API_Docs.md'

prefixes_to_scrape = [
    '/api/',
    '/basic/',
    '/media/',
    '/network/',
    '/image-recog/',
    '/ai-demo/'
]

def fetch_content(url):
    print(f"Fetching {url}... ")
    try:
        response = requests.get(url, timeout=10)
        response.encoding = 'utf-8'
        soup = BeautifulSoup(response.text, 'html.parser')
        main_content = soup.find('div', class_='vp-doc') or soup.find('main') or soup.find('div', class_='content')
        if not main_content:
            return url, None
            
        md = markdownify.markdownify(str(main_content), heading_style="ATX")
        return url, md
    except Exception as e:
        print(f"Error {url}: {e}")
        return url, None

def scrape_docs():
    res = requests.get(MAIN_PAGE, timeout=10)
    res.encoding = 'utf-8'
    soup = BeautifulSoup(res.text, 'html.parser')
    
    links = []
    for a in soup.find_all('a'):
        href = a.get('href')
        if not href: continue
        full_url = urllib.parse.urljoin(MAIN_PAGE, href)
        if full_url.startswith('https://wiki.lckfb.com/zh-hans/lushan-pi-k230/') and full_url not in links:
            path = urllib.parse.urlparse(full_url).path
            matches = any(path.startswith('/zh-hans/lushan-pi-k230' + p) for p in prefixes_to_scrape)
            if matches:
                links.append(full_url)
                
    print(f"Found {len(links)} documentation links to scrape. Using thread pool.")
    
    results = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=10) as executor:
        future_to_url = {executor.submit(fetch_content, url): url for url in links}
        for future in concurrent.futures.as_completed(future_to_url):
            url = future_to_url[future]
            try:
                u, md = future.result()
                if md:
                    results[u] = md
            except Exception as exc:
                print(f'{url} generated an exception: {exc}')

    print(f"Scraped {len(results)} pages successfully. Writing to file...")
    with open(OUT_FILE, 'w', encoding='utf-8') as f:
        f.write("# K230 CanMV 开发文档 (整理版)\n\n")
        f.write("> 本文档由 AI 自动摘录自 https://wiki.lckfb.com/zh-hans/lushan-pi-k230/\n\n")
        
        # Sort results sequentially as they appeared in 'links'
        for url in links:
            content = results.get(url)
            if content:
                f.write(f"\n\n---\n\n## 来源: {url}\n\n")
                f.write(content.strip())

if __name__ == '__main__':
    scrape_docs()
    print("All done!")
