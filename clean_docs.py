import re
import os

FILE_PATH = 'K230_API_Docs.md'

def clean_markdown(file_path):
    print(f"Reading {file_path}...")
    with open(file_path, 'r', encoding='utf-8') as f:
        text = f.read()
        
    original_len = len(text)
    print(f"Original length: {original_len} characters")

    # 1. Remove empty/anchor headers like: # [​](#micropython基础)
    text = re.sub(r'(?m)^#+ \[.*?\]\(#.*?\)\s*$', '', text)

    # 2. Fix floating code block language tags
    # Usually it looks like:
    # python\n\n```\n  or  c\n\n```\n
    text = re.sub(r'(?mi)^([a-z0-9_]+)\s*\n+```\s*\n', r'```\1\n', text)
    
    # Also handle the upper case C or Python that markdownify might have generated
    text = re.sub(r'(?i)(?m)^(c|python|bash|sh|cpp)\s*\n+```\s*', r'```\1\n', text)

    # 3. Remove line numbers that often follow code blocks
    # e.g. 1  \n 2 \n 3 \n
    text = re.sub(r'(```.*?\n```\s*\n)((?:\d+\s*\n)+)', r'\1', text, flags=re.DOTALL)
    
    # 4. Remove TODO blocks
    text = re.sub(r'(?m)^> 【TODO】.*$', '', text)

    # 5. Remove INFO/TIP block markers
    text = re.sub(r'(?m)^INFO\s*$', '', text)
    text = re.sub(r'(?m)^TIP\s*$', '', text)
    
    # 6. Condense multiple newlines
    text = re.sub(r'\n{3,}', '\n\n', text)

    print(f"Cleaned length: {len(text)} characters")
    
    with open(file_path, 'w', encoding='utf-8') as f:
        f.write(text)
        
    print("Cleanup complete!")

if __name__ == '__main__':
    clean_markdown(FILE_PATH)
