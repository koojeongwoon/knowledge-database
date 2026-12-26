import hashlib
import re
from typing import Dict, Any, List

import yaml


FRONTMATTER = re.compile(r"\A---[ \t]*\r?\n(.*?)^---[ \t]*(?:\r?\n|\Z)", re.DOTALL | re.MULTILINE)


def split_metadata(text: str) -> tuple[dict, str]:
    """Losslessly split the body. Never edit a document with a broken YAML header."""
    match = FRONTMATTER.match(text)
    if not match:
        if re.match(r"\A---[ \t]*\r?\n(?:\s*#[^\n]*\n)*\s*[\w.-]+[ \t]*:", text):
            raise ValueError("문서의 YAML 머리말을 닫는 --- 줄을 확인해 주세요.")
        return {}, text
    try:
        metadata = yaml.safe_load(match[1]) if match[1].strip() else {}
        if not isinstance(metadata, dict) or not all(isinstance(k, str) for k in metadata):
            raise ValueError
    except (ValueError, yaml.YAMLError) as exc:
        raise ValueError("문서의 YAML 머리말을 먼저 확인해 주세요.") from exc
    return metadata, text[match.end():]


def parse_markdown_content(content: str, file_path_for_log: str = None) -> Dict[str, Any]:
    """
    마크다운 텍스트 콘텐츠를 받아 YAML Frontmatter와 본문(body), 그리고 전체 파일의 SHA-256 해시를 리턴합니다.
    """
    content_hash = hashlib.sha256(content.encode('utf-8')).hexdigest()
    
    try:
        frontmatter, body = split_metadata(content)
    except ValueError:
        # Preserve legacy readable documents without exposing malformed metadata.
        match = FRONTMATTER.match(content)
        frontmatter, body = {}, content[match.end():] if match else content
        
    return {
        "frontmatter": frontmatter,
        "body": body.strip(),
        "content_hash": content_hash
    }

def comparable_hash(body: str) -> str | None:
    """Ignore a generated heading and whitespace, preserving meaningful signs and numbers."""
    text = re.sub(r"\A\s*# [^\n]*(?:\n|\Z)", "", body)
    plain = " ".join(text.casefold().split())
    return hashlib.sha256(plain.encode()).hexdigest() if plain else None


def extract_wiki_links(body: str) -> List[str]:
    """
    본문에서 [[WikiLink]] 형식의 링크 대상 단어들을 추출합니다.
    """
    pattern = re.compile(r'\[\[(.*?)\]\]')
    # 파이프(|) 기호가 포함된 경우(예: [[이름|별칭]]), 실제 타겟명은 파이프 앞부분임
    raw_links = pattern.findall(body)
    cleaned_links = []
    for link in raw_links:
        target = link.split('|')[0].strip()
        if target:
            cleaned_links.append(target)
    return list(set(cleaned_links))

def split_markdown_by_headers(body: str) -> List[Dict[str, Any]]:
    """
    마크다운 문서를 헤더(H2: '##', H3: '###') 기준으로 쪼개어 중대형 단락(Parent Chunk)을 반환합니다.
    만약 헤더가 하나도 없는 단순 문서라면 전체 본문을 단일 단락으로 반환합니다.
    """
    lines = body.split('\n')
    chunks = []
    current_header = "Intro"
    current_lines = []
    
    # 헤더 매칭 정규식 (## 또는 ###)
    header_pattern = re.compile(r'^(##|###)\s+(.*)$')
    
    for line in lines:
        match = header_pattern.match(line.strip())
        if match:
            # 기존 축적된 내용이 있다면 저장
            accumulated = '\n'.join(current_lines).strip()
            if accumulated or len(chunks) == 0:
                chunks.append({
                    "header": current_header,
                    "content": accumulated if accumulated else "Intro Content"
                })
            current_header = match.group(2).strip()
            current_lines = []
        else:
            current_lines.append(line)
            
    # 마지막 남은 단락 저장
    accumulated = '\n'.join(current_lines).strip()
    if accumulated or len(chunks) == 0:
        chunks.append({
            "header": current_header,
            "content": accumulated
        })
        
    return chunks

def chunk_text(text: str, max_chars: int = 300, overlap: int = 50) -> List[str]:
    """
    부모 단락의 본문을 200~300자 단위의 작은 자식 조각(Child Chunk)으로 분할합니다.
    슬라이딩 윈도우 기반으로 단락 간 문맥 보완을 위해 overlap을 둡니다.
    """
    if len(text) <= max_chars:
        return [text]
        
    chunks = []
    start = 0
    while start < len(text):
        end = start + max_chars
        chunk = text[start:end]
        chunks.append(chunk)
        start += (max_chars - overlap)
        
    return chunks
