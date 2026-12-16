import time
import re
import sys
from datetime import datetime
from zoneinfo import ZoneInfo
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
DAILY_TABLE = "daily_data_points"
DATASET_ID = 422
COMMODITY = "SILVER"
SOURCE_NOTE = "MCX SILVER Ahmedabad spot; INR per 1 kg; latest observed session per date"
MAX_NAV_ATTEMPTS = 3   # Number of full navigation retries (site load through table load)
RESULT_WAIT_SECONDS = 25   # How long to wait for data rows after clicking 'Show'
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

# Automation detection bypass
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


def parse_daily_dates(raw_date):
    """
    Handles the format: '15 Dec 2026' -> period_label '2026-12-15',
    period_start '2026-12-15', period_end '2026-12-15'.

    period_label is kept in the same ISO 'YYYY-MM-DD' form as period_start/
    period_end, matching the convention already used for every existing row
    of this dataset in Supabase (e.g. '2026-12-16', '2026-12-15', ...).
    Using the raw scraped format ('15 Dec 2026') here previously caused a
    duplicate insert: the label didn't match the existing ISO-format rows,
    so the duplicate check below thought the date was new.
    """
    try:
        dt = datetime.strptime(raw_date.strip(), "%d %b %Y")
        date_str = dt.strftime("%Y-%m-%d")
        period_label = date_str
        return period_label, date_str, date_str
    except Exception as e:
        print(f"Error parsing daily date '{raw_date}': {e}")
        return None, None, None


def period_exists(table_name, dataset_id, period_start):
    """
    Checks whether a row for this date already exists - matched on
    period_start (an actual 'date' column), not on the period_label text.
    This is the authoritative check: period_label is just a display string
    and its format can vary/drift, but period_start is always the ISO
    date, so matching on it is immune to any text-formatting mismatch.
    """
    response = supabase.table(table_name).select("id").eq("dataset_id", dataset_id).eq("period_start", period_start).execute()
    return len(response.data) > 0


def set_date_field_by_id(driver, element_id, iso_date_value):
    """
    Fills the REAL date input (type="date", id='ArchiveFromDate' / 'ArchiveToDate',
    value format 'YYYY-MM-DD') that MCX's archive query is actually bound to.

    NOTE: The visible text box next to the 'From Date' / 'To Date' labels
    (id 'ArchiveFromDateDisplay' / 'ArchiveToDateDisplay', format 'DD/MM/YYYY')
    is only a cosmetic companion field. Setting that text box's .value and
    dispatching plain 'input'/'change' events (as the old version of this
    script did) updates the text you SEE but does not update the framework's
    bound state, so the archive query silently runs against whatever date
    was already in the real field (usually just "today", with "To Date"
    left blank) -- which is why no rows ever came back on trading days.

    Setting the real field with React's native value-setter trick below
    updates BOTH the real field and the display text box together.
    """
    field = driver.find_element(By.ID, element_id)
    driver.execute_script(
        """
        var el = arguments[0];
        var proto = Object.getPrototypeOf(el);
        var desc = Object.getOwnPropertyDescriptor(proto, 'value');
        desc.set.call(el, arguments[1]);
        el.dispatchEvent(new Event('input', {bubbles: true}));
        el.dispatchEvent(new Event('change', {bubbles: true}));
        """,
        field,
        iso_date_value,
    )
    print(f"{element_id} set to {iso_date_value} (field now shows '{field.get_attribute('value')}').")


def navigate_to_table(driver, wait, filter_date_iso):
    """
    Full flow from opening the site to the archive table being loaded.
    Raises an Exception on failure at any step (caller handles the retry).
    filter_date_iso must be 'YYYY-MM-DD'.
    """
    print("Opening page...")
    driver.get("https://www.mcxindia.com/market-data/spot-market-price#Archive")

    print("Waiting explicitly for the page to settle...")
    time.sleep(8)
    driver.save_screenshot("step1_initial_page.png")

    print("Opening the Commodity dropdown...")
    dropdown = wait.until(EC.element_to_be_clickable((By.XPATH, "//input[@id='Archive-Commodity-search']/parent::p")))
    try:
        dropdown.click()
    except Exception:
        driver.execute_script("arguments[0].click();", dropdown)
    time.sleep(2)
    driver.save_screenshot("step2_dropdown_opened.png")

    print(f"Selecting '{COMMODITY}' from the dropdown...")
    option = wait.until(EC.element_to_be_clickable((By.XPATH, f"//li[contains(@id, 'Archive-Commodity-option')][normalize-space(.)='{COMMODITY}']")))
    try:
        option.click()
    except Exception:
        driver.execute_script("arguments[0].click();", option)
    time.sleep(2)
    driver.save_screenshot("step3_commodity_selected.png")

    print("Filling the From Date and To Date fields...")
    set_date_field_by_id(driver, "ArchiveFromDate", filter_date_iso)
    set_date_field_by_id(driver, "ArchiveToDate", filter_date_iso)
    time.sleep(1)
    driver.save_screenshot("step4_dates_filled.png")

    print("Clicking the Show button...")
    show_btn = wait.until(EC.element_to_be_clickable((By.ID, "btnArchive")))
    try:
        show_btn.click()
    except Exception:
        driver.execute_script("arguments[0].click();", show_btn)
    time.sleep(5)
    driver.save_screenshot("step5_show_clicked.png")

    print("Waiting for the archive table...")
    wait.until(EC.presence_of_element_located((By.ID, "Archive-tabledata")))
    print("SUCCESS: Table loaded.")
    driver.save_screenshot("step6_table_loaded.png")


# The date filter uses DD/MM/YYYY for display/logging, and the market runs on IST dates.
# The real query field (ArchiveFromDate/ArchiveToDate) needs ISO 'YYYY-MM-DD'.
now_ist = datetime.now(ZoneInfo("Asia/Kolkata"))
filter_date = now_ist.strftime("%d/%m/%Y")
filter_date_iso = now_ist.strftime("%Y-%m-%d")
print(f"Target date (IST): {filter_date}")

driver, wait = create_driver()

try:
    # ---- Run the full navigation flow with retries ----
    navigation_success = False
    for attempt in range(1, MAX_NAV_ATTEMPTS + 1):
        try:
            print(f"\n--- Navigation attempt {attempt}/{MAX_NAV_ATTEMPTS} ---")
            navigate_to_table(driver, wait, filter_date_iso)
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

    print("Waiting for the data row...")
    data_row = None
    end_time = time.time() + RESULT_WAIT_SECONDS
    while time.time() < end_time:
        rows = driver.find_elements(By.XPATH, "//table[@id='Archive-tabledata']/tbody/tr[count(td)>=7]")
        if rows:
            data_row = rows[0]
            break
        time.sleep(1)

    if data_row is None:
        print(f"No data rows for {filter_date} (market closed - weekend/holiday). Nothing to insert.")
        sys.exit(0)

    cells = data_row.find_elements(By.XPATH, "./td")
    raw_price = (cells[3].get_attribute("textContent") or "").strip()
    raw_date = (cells[5].get_attribute("textContent") or "").strip()
    raw_time = (cells[6].get_attribute("textContent") or "").strip()
    print(f"Topmost row -> Spot Price: '{raw_price}', Date: '{raw_date}', Time: '{raw_time}'")

    failed_rows = []
    valid_rows_count = 0
    period_label = raw_date
    try:
        if not raw_price or not raw_date or not raw_time:
            raise Exception("Spot Price / Date / Time cell is empty.")

        # Value is copied as-is (commas removed, '.00' kept)
        value = raw_price.replace(',', '').strip()
        float(value)   # sanity check: must be numeric

        period_label, period_start, period_end = parse_daily_dates(raw_date)
        if not period_label:
            raise Exception(f"Could not parse date '{raw_date}'.")

        note = f"Last available MCX spot session at {raw_time} IST"
        print(f"\nProcessing Daily Row -> Date: {period_label}, Value: {value}, Note: {note}")

        # Step 1: Check if a row for this date already exists in DAILY_TABLE (daily_data_points),
        # matched on period_start (the ISO date), not on period_label text.
        if period_exists(DAILY_TABLE, DATASET_ID, period_start):
            print(f"Skip: '{period_start}' already exists in '{DAILY_TABLE}'.")
        else:
            # Step 2: Not found - genuinely new data, insert into DAILY_TABLE
            print(f"'{period_start}' is absent from '{DAILY_TABLE}'. Inserting new record...")

            data_to_insert = {
                "dataset_id": DATASET_ID,
                "period_type": "DAY",
                "period_label": period_label,
                "period_start": period_start,
                "period_end": period_end,
                "value": value,
                "note": note,
                "is_active": True,
                "source_note": SOURCE_NOTE,
                "created_by": "c7dcaab6-1312-4d08-8b39-d327827d885f"
            }

            insert_resp = supabase.table(DAILY_TABLE).insert(data_to_insert).execute()
            valid_rows_count += 1
            print(f"SUCCESS: New data for {period_label} inserted into '{DAILY_TABLE}'.")

    except Exception as row_err:
        print(f"Row operation error: {row_err}")
        failed_rows.append({"period_label": period_label, "error": str(row_err)})

    print(f"\nScraping complete! {valid_rows_count} new row(s) inserted.")

    if failed_rows:
        print(f"\nWARNING: {len(failed_rows)} row(s) failed while processing:")
        for f in failed_rows:
            print(f"  - {f['period_label']}: {f['error']}")
        sys.exit(1)

finally:
    try:
        driver.quit()
    except Exception:
        pass
    print("Browser closed.")
