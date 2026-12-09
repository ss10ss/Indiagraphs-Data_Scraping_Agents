import time
import re
import sys
import calendar
from selenium import webdriver
from selenium.webdriver.chrome.service import Service
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC
from webdriver_manager.chrome import ChromeDriverManager
from supabase import create_client, Client
import os

# =====================================================================
# CONFIGURATION: Target Tables & Dataset Specs
# =====================================================================
CHECK_TABLE = "data_points"
DRAFT_TABLE = "data_points_draft"
MONTHLY_DATASET_ID = 212
MAX_NAV_ATTEMPTS = 3

ROW_MATCH_TEXT = "Credit Card Outstanding"
# =====================================================================

# Supabase Credentials
SUPABASE_URL = os.environ.get("SUPABASE_URL", "YOUR_SUPABASE_URL")
SUPABASE_KEY = os.environ.get("SUPABASE_KEY", "YOUR_SUPABASE_KEY")
supabase: Client = create_client(SUPABASE_URL, SUPABASE_KEY)

# Chrome Options Setup
chrome_options = Options()
chrome_options.add_argument("--headless=new")
chrome_options.add_argument("--no-sandbox")
chrome_options.add_argument("--disable-dev-shm-usage")
chrome_options.add_argument("--disable-gpu")
chrome_options.page_load_strategy = 'eager'

chrome_options.add_argument("--disable-blink-features=AutomationControlled")
chrome_options.add_experimental_option("excludeSwitches", ["enable-automation"])
chrome_options.add_experimental_option("useAutomationExtension", False)

chrome_options.add_argument("--window-size=1366,768")
chrome_options.add_argument("--user-agent=Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")


def create_driver():
    d = webdriver.Chrome(service=Service(ChromeDriverManager().install()), options=chrome_options)
    d.set_page_load_timeout(90)
    w = WebDriverWait(d, 60)
    return d, w


def parse_monthly_dates(period_label):
    """
    Handles the format: 'Aug 2026' -> (2026-08-01, 2026-08-31)
    """
    try:
        parts = period_label.strip().split()
        if len(parts) != 2:
            return None, None

        month_str, year_str = parts[0].title(), parts[1]
        month_modules = {v: k for k, v in enumerate(calendar.month_abbr)}
        month_num = month_modules.get(month_str[:3])

        if not month_num:
            return None, None

        year = int(year_str)
        start_date = f"{year}-{month_num:02d}-01"
        last_day = calendar.monthrange(year, month_num)[1]
        end_date = f"{year}-{month_num:02d}-{last_day:02d}"

        return start_date, end_date
    except Exception as e:
        print(f"Error parsing monthly date: {e}")
        return None, None


def period_exists(table_name, dataset_id, period_label):
    """
    Checks whether a period_label exists in a table - a direct match, plus a
    safe fallback that normalizes en-dash/hyphen differences.
    """
    response = supabase.table(table_name).select("period_label").eq("dataset_id", dataset_id).eq("period_label", period_label).execute()
    if len(response.data) > 0:
        return True

    all_records = supabase.table(table_name).select("period_label").eq("dataset_id", dataset_id).execute()
    normalized_target = period_label.replace("–", "-").strip()
    for rec in all_records.data:
        db_label = rec.get("period_label", "").replace("–", "-").strip()
        if db_label == normalized_target:
            return True
    return False


def navigate_to_table(driver, wait):
    """
    Full flow: Publications page -> RBI Bulletin -> latest bulletin's
    "Deployment of Gross Bank Credit by Major Sectors" page.
    Raises an Exception on failure at any step (caller handles the retry).
    """
    print("Opening Publications page...")
    driver.get("https://www.rbi.org.in/Scripts/Publications.aspx?publication=Monthly")
    time.sleep(8)
    driver.save_screenshot("step1_publications_page.png")

    print("Clicking 'RBI Bulletin' link...")
    # Matched by href (not just text) to avoid accidentally grabbing the
    # hidden duplicate "RBI Bulletin" link inside the top navbar's
    # "Publications" dropdown, which has a different/relative href and is
    # not clickable until that dropdown is hovered/open.
    bulletin_link = wait.until(EC.element_to_be_clickable(
        (By.XPATH, "//a[@href='BS_ViewBulletin.aspx' and normalize-space(text())='RBI Bulletin']")
    ))
    try:
        bulletin_link.click()
    except Exception:
        driver.execute_script("arguments[0].click();", bulletin_link)
    time.sleep(8)
    driver.save_screenshot("step2_bulletin_listing.png")

    print("Locating 'Deployment of Gross Bank Credit by Major Sectors' link...")
    # The link text on the bulletin page is prefixed with a running item
    # number (e.g. "15. Deployment of Gross Bank Credit by Major Sectors"),
    # so this is matched with contains() rather than an exact match, and
    # additionally scoped to class="link2" as seen on the actual page.
    sector_link = wait.until(EC.element_to_be_clickable(
        (By.XPATH, "//a[contains(@class, 'link2') and contains(normalize-space(text()), 'Deployment of Gross Bank Credit by Major Sectors')]")
    ))
    try:
        sector_link.click()
    except Exception:
        driver.execute_script("arguments[0].click();", sector_link)
    time.sleep(8)
    driver.save_screenshot("step3_sector_table_page.png")

    print("Waiting for table elements to be validated...")
    wait.until(EC.presence_of_element_located(
        (By.XPATH, f"//td[contains(normalize-space(text()), '{ROW_MATCH_TEXT}')]")
    ))
    print("SUCCESS: Table loaded, target row found.")


def get_current_year_and_month_subheaders(driver):
    """
    Reads the table's two-row header block and returns:
      - current_year: the calendar year text from the group-header row's
        colspan="2" cell (e.g. '2026'), which spans the two dated
        sub-columns for the current year.
      - month_subheaders: the two dated sub-header texts under that
        colspan="2" group (e.g. ['Aug. 31', 'Sep. 30']).

    Real DOM structure (confirmed from the live page):
      Row 1 (group headers, 5 <td>):
        [0] 'Mar. 31, 2026' (rowspan=2)
        [1] '2025'          (single year, previous)
        [2] '2026'          (colspan=2, current year - the one we want)
        [3] 'Financial year so far'
        [4] 'Y-o-Y'
      Row 2 (sub headers, 5 <td>, the rowspan=2 cell from Row 1 does NOT
      repeat here):
        [0] 'Sep. 19'   -> under Row 1's '2025'
        [1] 'Aug. 31'   -> under Row 1's '2026' (colspan=2), 1st of 2
        [2] 'Sep. 30'   -> under Row 1's '2026' (colspan=2), 2nd of 2
        [3] '2026-27'   -> under 'Financial year so far'
        [4] '2026'      -> under 'Y-o-Y'

    The colspan="2" cell in Row 1 is always the current-year group (it is
    the only multi-column group among the dated columns), so it is located
    directly via its colspan attribute rather than by position, making this
    resilient to the exact column count/order as long as that structural
    pattern holds.
    """
    table_root = ("//table[.//td[contains(normalize-space(text()), '" + ROW_MATCH_TEXT + "')]]")

    # Row 1: the group-header row containing the colspan="2" current-year cell.
    current_year_cell = driver.find_element(
        By.XPATH,
        f"{table_root}//tr[td[@colspan='2']]/td[@colspan='2']"
    )
    current_year = (current_year_cell.text or "").strip()

    # That row's index among all rows in the table, so we can grab the very
    # next row (Row 2, the sub-header row) regardless of absolute position.
    group_header_row = driver.find_element(By.XPATH, f"{table_root}//tr[td[@colspan='2']]")
    sub_header_row = group_header_row.find_element(By.XPATH, "following-sibling::tr[1]")
    sub_header_cells = sub_header_row.find_elements(By.TAG_NAME, "td")
    sub_header_texts = [(c.text or "").strip() for c in sub_header_cells]

    # The current year's two dated sub-columns are the 2nd and 3rd cells
    # in the sub-header row (index 1 and 2), per the confirmed structure:
    # [0]=Sep.19 (prev year), [1]=Aug.31 (current year, col A),
    # [2]=Sep.30 (current year, col B), [3]=FY so far, [4]=Y-o-Y.
    if len(sub_header_texts) < 3:
        return current_year, []

    month_subheaders = sub_header_texts[1:3]
    return current_year, month_subheaders


def extract_row_values(driver):
    """
    Locates the Credit Card Outstanding row and returns its <td> cell texts,
    in order, excluding the first (label) cell.
    """
    row = driver.find_element(
        By.XPATH,
        f"//tr[td[contains(normalize-space(text()), '{ROW_MATCH_TEXT}')]]"
    )
    cells = row.find_elements(By.TAG_NAME, "td")
    values = [(c.text or "").strip() for c in cells[1:]]
    return values


driver, wait = create_driver()

try:
    # ---- Run the full navigation flow with retries ----
    navigation_success = False
    for attempt in range(1, MAX_NAV_ATTEMPTS + 1):
        try:
            print(f"\n--- Navigation attempt {attempt}/{MAX_NAV_ATTEMPTS} ---")
            navigate_to_table(driver, wait)
            navigation_success = True
            break
        except Exception as e:
            print(f"Error during navigation attempt {attempt}: {e}")
            try:
                driver.save_screenshot(f"step_fail_attempt{attempt}.png")
            except Exception:
                pass
            if attempt == MAX_NAV_ATTEMPTS:
                break
            try:
                driver.quit()
            except Exception:
                pass
            time.sleep(10)
            driver, wait = create_driver()

    if not navigation_success:
        print("CRITICAL: All navigation attempts failed.")
        sys.exit(1)

    # =====================================================================
    # Credit Card Outstanding (dataset_id 212) - only the 2 "current year"
    # dated sub-columns under the last calendar-year group header are
    # scraped each run (e.g. 'Aug. 31' and 'Sep. 30' under '2026').
    # =====================================================================
    print(f"\n=== Processing Credit Card Outstanding (dataset_id {MONTHLY_DATASET_ID}) ===")

    current_year, month_subheaders = get_current_year_and_month_subheaders(driver)
    print(f"Current year (from colspan=2 group header): {current_year}")
    print(f"Current-year month sub-headers: {month_subheaders}")

    row_values = extract_row_values(driver)
    print(f"Row values found: {row_values}")

    # Data row layout (confirmed from the real DOM, 6 <td> after the label):
    # [0] Mar. 31, <FY end year>   -> skip (year-end anchor, not a monthly point)
    # [1] <value> (previous year, Sep.19)  -> skip (previous calendar year)
    # [2] <value> (current year, month A)  -> SCRAPE (aligns with month_subheaders[0])
    # [3] <value> (current year, month B)  -> SCRAPE (aligns with month_subheaders[1])
    # [4] Financial year so far (%) -> skip (growth %, not a value)
    # [5] Y-o-Y (%)                  -> skip (growth %, not a value)
    if not current_year or len(month_subheaders) < 2 or len(row_values) < 4:
        print("CRITICAL: Could not resolve the current year and its two dated sub-columns. Aborting scrape.")
        sys.exit(1)

    # The two "current year" dated values are at index 2 and 3 of row_values,
    # aligned respectively with month_subheaders[0] and month_subheaders[1].
    target_indices = [2, 3]

    month_items = []
    for pos, idx in enumerate(target_indices):
        date_label = month_subheaders[pos]  # e.g. 'Aug. 31' or 'Sep. 30'
        value_raw = row_values[idx]         # e.g. '299201'

        month_match = re.match(r"([A-Za-z]{3,})\.?\s*\d{1,2}", date_label)
        if not month_match:
            print(f"Skip: could not parse month from sub-header '{date_label}'.")
            continue

        month_abbr_raw = month_match.group(1)[:3].title()
        period_label = f"{month_abbr_raw} {current_year}"

        if not value_raw or value_raw == "-":
            print(f"Skip: '{period_label}' has no value ('{value_raw}').")
            continue

        try:
            value = float(value_raw.replace(',', '').strip())
        except Exception:
            print(f"Skip: could not parse value '{value_raw}' for '{period_label}'.")
            continue

        month_items.append({"period_label": period_label, "value": value})

    print(f"Months to process: {month_items}")

    monthly_valid_count = 0
    monthly_failed = []
    for item in month_items:
        try:
            period_label = item["period_label"]
            value = item["value"]

            print(f"\nProcessing Monthly -> Month: {period_label}, Value: {value}")

            if period_exists(CHECK_TABLE, MONTHLY_DATASET_ID, period_label):
                print(f"Skip: '{period_label}' already exists in '{CHECK_TABLE}'.")
                continue
            if period_exists(DRAFT_TABLE, MONTHLY_DATASET_ID, period_label):
                print(f"Skip: '{period_label}' already exists in '{DRAFT_TABLE}'.")
                continue

            print(f"'{period_label}' is absent from both tables. Inserting new record into '{DRAFT_TABLE}'...")
            period_start, period_end = parse_monthly_dates(period_label)

            data_to_insert = {
                "dataset_id": MONTHLY_DATASET_ID,
                "period_type": "MONTH",
                "period_label": period_label,
                "period_start": period_start,
                "period_end": period_end,
                "value": value,
                "is_active": False,
                "created_by": "c7dcaab6-1312-4d08-8b39-d327827d885f"
            }
            supabase.table(DRAFT_TABLE).insert(data_to_insert).execute()
            monthly_valid_count += 1
            print(f"SUCCESS: New data for {period_label} inserted into '{DRAFT_TABLE}'.")

        except Exception as row_err:
            print(f"Row operation error: {row_err}")
            monthly_failed.append({"period_label": item.get("period_label", "unknown"), "error": str(row_err)})
            continue

    print(f"\nMonthly scraping complete! {monthly_valid_count} new row(s) inserted.")

    if monthly_failed:
        print(f"\nWARNING: {len(monthly_failed)} row(s) failed while processing:")
        for f in monthly_failed:
            print(f"  - {f['period_label']}: {f['error']}")
        sys.exit(1)

finally:
    try:
        driver.quit()
    except Exception:
        pass
    print("Browser closed.")
