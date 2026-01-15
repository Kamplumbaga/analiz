import argparse
import logging
import os
import time
from dataclasses import dataclass
from typing import Iterable, List, Optional, Sequence, Tuple

from openpyxl import Workbook, load_workbook
from selenium import webdriver
from selenium.common.exceptions import TimeoutException, WebDriverException
from selenium.webdriver.common.by import By
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.chrome.service import Service
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC


@dataclass
class Config:
    links_xlsx: str
    output_xlsx: str
    chromedriver_path: str
    headless: bool = False
    window_size: str = "1280,2200"
    scroll_pause_s: float = 1.0
    max_scrolls: int = 80
    stagnation_limit: int = 12
    expand_loops: int = 50
    wait_s: int = 20


DEFAULT_HEADERS = ["video_url", "username", "username_xpath", "comment", "comment_xpath"]


def build_logger() -> logging.Logger:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
    )
    return logging.getLogger("tiktok-scraper")


def start_driver(config: Config) -> webdriver.Chrome:
    opts = Options()

    if config.headless:
        opts.add_argument("--headless=new")

    opts.add_argument("--no-sandbox")
    opts.add_argument("--disable-gpu")
    opts.add_argument(f"--window-size={config.window_size}")
    opts.add_argument("--lang=tr-TR,tr")

    # TikTok anti-bot mitigations
    opts.add_argument("--disable-blink-features=AutomationControlled")
    opts.add_experimental_option("excludeSwitches", ["enable-automation"])
    opts.add_experimental_option("useAutomationExtension", False)

    # Chrome UA
    opts.add_argument(
        "user-agent=Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/141.0.7390.123 Safari/537.36"
    )

    service = Service(config.chromedriver_path)
    driver = webdriver.Chrome(service=service, options=opts)

    # webdriver flag remove
    driver.execute_cdp_cmd(
        "Page.addScriptToEvaluateOnNewDocument",
        {
            "source": """
            Object.defineProperty(navigator, 'webdriver', {
                get: () => undefined
            });
            """
        },
    )

    return driver


def read_urls(path: str) -> List[str]:
    wb = load_workbook(path, read_only=True)
    ws = wb.active
    urls: List[str] = []
    for i, row in enumerate(ws.iter_rows(values_only=True)):
        if i == 0 and str(row[0]).strip().lower() == "url":
            continue
        if row[0]:
            urls.append(str(row[0]).strip())
    wb.close()
    return urls


def append_rows(path: str, rows: Iterable[Sequence[str]]) -> None:
    if os.path.exists(path):
        wb = load_workbook(path)
        ws = wb.active
    else:
        wb = Workbook()
        ws = wb.active
        ws.append(DEFAULT_HEADERS)

    for row in rows:
        ws.append(list(row))

    wb.save(path)


def open_comments_panel(driver: webdriver.Chrome, wait_s: int, logger: logging.Logger) -> None:
    try:
        btn = WebDriverWait(driver, wait_s).until(
            EC.element_to_be_clickable(
                (By.XPATH, "//span[@data-e2e='comment-icon']/ancestor::button")
            )
        )
        driver.execute_script("arguments[0].click();", btn)
        time.sleep(1.5)
        logger.info("Comment panel opened")
    except TimeoutException:
        logger.warning("Comment button not found")


def find_comment_container(driver: webdriver.Chrome) -> Optional[webdriver.remote.webelement.WebElement]:
    containers = driver.find_elements(
        By.XPATH,
        "//div[@data-e2e='comment-list'] | //div[contains(@class,'DivCommentListContainer')]",
    )
    return containers[0] if containers else None


def scroll_to_bottom(
    driver: webdriver.Chrome,
    container: Optional[webdriver.remote.webelement.WebElement],
    pause_s: float,
    max_scrolls: int,
    stagnation_limit: int,
) -> None:
    last = -1
    stagnation = 0
    scroll_target = "arguments[0]" if container else "window"
    height_script = (
        "return arguments[0].scrollHeight" if container else "return document.body.scrollHeight"
    )
    scroll_script = (
        "arguments[0].scrollBy(0, 1200)" if container else "window.scrollBy(0, 1200)"
    )

    for _ in range(max_scrolls):
        driver.execute_script(scroll_script, container)
        time.sleep(pause_s)
        cur = driver.execute_script(height_script, container) if container else driver.execute_script(height_script)
        if cur == last:
            stagnation += 1
        else:
            stagnation = 0
        last = cur
        if stagnation >= stagnation_limit:
            break


def expand_all(driver: webdriver.Chrome, loops: int) -> None:
    for _ in range(loops):
        buttons = driver.find_elements(
            By.XPATH,
            "//span[contains(text(),'yanıt') or contains(text(),'görüntüle')]",
        )
        if not buttons:
            break
        for button in buttons:
            try:
                driver.execute_script(
                    "arguments[0].scrollIntoView({block:'center'});", button
                )
                time.sleep(0.1)
                button.click()
                time.sleep(0.2)
            except WebDriverException:
                continue


def get_xpath(driver: webdriver.Chrome, el: webdriver.remote.webelement.WebElement) -> str:
    return driver.execute_script(
        """
        function getXPath(el){
            if(el===document.body) return '/html/body';
            var ix=0;
            var siblings=el.parentNode.childNodes;
            for(var i=0;i<siblings.length;i++){
                var sib=siblings[i];
                if(sib===el) return getXPath(el.parentNode)+'/'+el.tagName.toLowerCase()+'['+(ix+1)+']';
                if(sib.nodeType===1 && sib.tagName===el.tagName) ix++;
            }
        }
        return getXPath(arguments[0]);
        """,
        el,
    )


def find_comment_blocks(driver: webdriver.Chrome) -> List[webdriver.remote.webelement.WebElement]:
    candidates = [
        "//div[@data-e2e='comment-item']",
        "//div[contains(@class,'DivCommentObjectWrapper')]",
    ]
    for xpath in candidates:
        blocks = driver.find_elements(By.XPATH, xpath)
        if blocks:
            return blocks
    return []


def collect_comments(driver: webdriver.Chrome) -> List[Tuple[str, str, str, str]]:
    rows: List[Tuple[str, str, str, str]] = []
    blocks = find_comment_blocks(driver)

    for block in blocks:
        try:
            user = block.find_element(
                By.XPATH, ".//p[contains(@class,'TUXText--weight-medium')]"
            )
            comment = block.find_element(By.XPATH, ".//span[contains(@class,'TUXText')]")
            rows.append(
                (
                    user.text.strip(),
                    get_xpath(driver, user),
                    comment.text.strip(),
                    get_xpath(driver, comment),
                )
            )
        except WebDriverException:
            continue
    return rows


def parse_args() -> Config:
    parser = argparse.ArgumentParser(description="TikTok yorum toplama")
    parser.add_argument("--links-xlsx", required=True, help="URL listesi")
    parser.add_argument("--output-xlsx", required=True, help="Yorum çıktısı")
    parser.add_argument("--chromedriver-path", required=True, help="Chromedriver yolu")
    parser.add_argument("--headless", action="store_true", help="Headless mod")
    parser.add_argument("--wait-s", type=int, default=20, help="Bekleme süresi (sn)")
    parser.add_argument("--max-scrolls", type=int, default=80, help="Max scroll sayısı")
    parser.add_argument("--stagnation-limit", type=int, default=12, help="Durma eşiği")
    args = parser.parse_args()

    return Config(
        links_xlsx=args.links_xlsx,
        output_xlsx=args.output_xlsx,
        chromedriver_path=args.chromedriver_path,
        headless=args.headless,
        wait_s=args.wait_s,
        max_scrolls=args.max_scrolls,
        stagnation_limit=args.stagnation_limit,
    )


def main() -> None:
    config = parse_args()
    logger = build_logger()

    urls = read_urls(config.links_xlsx)
    if not urls:
        logger.warning("URL listesi boş")
        return

    driver = start_driver(config)

    try:
        for i, url in enumerate(urls, 1):
            logger.info("[%s/%s] %s", i, len(urls), url)
            driver.get(url)

            WebDriverWait(driver, config.wait_s).until(
                EC.presence_of_element_located((By.TAG_NAME, "body"))
            )
            time.sleep(2)

            open_comments_panel(driver, config.wait_s, logger)
            container = find_comment_container(driver)
            scroll_to_bottom(
                driver,
                container,
                config.scroll_pause_s,
                config.max_scrolls,
                config.stagnation_limit,
            )
            expand_all(driver, config.expand_loops)

            comments = collect_comments(driver)
            append_rows(config.output_xlsx, [(url, *c) for c in comments])
            logger.info("yorum: %s", len(comments))
    finally:
        driver.quit()
        logger.info("Bitti → %s", config.output_xlsx)


if __name__ == "__main__":
    main()
