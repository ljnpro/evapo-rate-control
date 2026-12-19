"""Build the letter-size Software Guide with Python 3, Pillow and ReportLab 4.

Run python docs/source/software_guide.py from the repository root. Install
Times New Roman or set EVAPO_FONT_DIR to the directory containing the fonts.
"""
import os
from pathlib import Path

from PIL import Image
from reportlab.lib.pagesizes import letter
from reportlab.lib.utils import ImageReader, simpleSplit
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen.canvas import Canvas

WIDTH, HEIGHT = letter
LEFT = 72
BODY = WIDTH - 2 * LEFT
TITLE = "Evapo-Rate Software Guide"
REGULAR, BOLD = "TimesNewRoman", "TimesNewRomanBold"


def load_fonts():
    directories = [
        Path(os.getenv("WINDIR", "C:/Windows")) / "Fonts",
        Path("/System/Library/Fonts/Supplemental"),
    ]
    if os.getenv("EVAPO_FONT_DIR"):
        directories.insert(0, Path(os.environ["EVAPO_FONT_DIR"]))
    for folder in directories:
        for pair in [("times.ttf", "timesbd.ttf"),
                     ("Times New Roman.ttf", "Times New Roman Bold.ttf")]:
            if all((folder / name).is_file() for name in pair):
                for font, name in zip((REGULAR, BOLD), pair):
                    pdfmetrics.registerFont(TTFont(font, str(folder / name)))
                return
    raise FileNotFoundError("Set EVAPO_FONT_DIR to the folder containing Times New Roman.")


def build(root, output):
    load_fonts()
    images = root / "docs/images"
    pdf = Canvas(str(output), pagesize=letter, invariant=1, pageCompression=1,
                 initialFontName=REGULAR)
    pdf.setTitle(TITLE)
    pdf.setAuthor("Team 18")
    pdf.setSubject("Evapo-Rate R51.2 for Windows x64")
    pdf.setCreator("Team 18")
    y = 0

    def line(text, x=LEFT, size=12, font=REGULAR, centered=False):
        width = pdfmetrics.stringWidth(text, font, size)
        if centered:
            x = (WIDTH - width) / 2
        if x < LEFT - 0.01 or x + width > WIDTH - LEFT + 0.01:
            raise ValueError(f"Line exceeds the manual margins: {text}")
        pdf.setFont(font, size)
        pdf.drawString(x, HEIGHT - y, text)

    def page(index, heading):
        nonlocal y
        pdf.bookmarkPage(str(index))
        pdf.addOutlineEntry(heading, str(index))
        pdf.setFillGray(0)
        y = 79
        line(heading, size=19, font=BOLD)
        y = 106

    def footer(index):
        nonlocal y
        if y - 21 > 721:
            raise ValueError(f"Page {index} ends too low at {y - 21:.1f}")
        y = 760
        line(f"{TITLE}    {index}", size=10, centered=True)
        pdf.showPage()

    def section(heading):
        nonlocal y
        y += 4
        line(heading, size=13, font=BOLD)
        y += 19

    def paragraph(text, number=None):
        nonlocal y
        indent = 20 if number else 0
        if number:
            line(f"{number}.")
        for row in simpleSplit(text, REGULAR, 12, BODY - indent):
            line(row, x=LEFT + indent)
            y += 15
        y += 6

    def picture(filename, width, crop=None):
        nonlocal y
        with Image.open(images / filename) as source:
            im = source.crop(crop) if crop else source
            height = im.height * width / im.width
            y += height
            pdf.drawImage(ImageReader(im), (WIDTH - width) / 2, HEIGHT - y, width, height)

    def caption(text):
        nonlocal y
        y += 13
        line(text, size=11, centered=True)
        y += 21

    page(1, "Open a recorded experiment")
    paragraph("On a 64-bit Windows PC with an Intel or AMD processor, extract the ZIP file. "
              "Double-click Evapo-Rate Setup.exe to install the program for your account.")
    paragraph("Open the Evapo-Rate folder in the Windows Start menu and click Example Plot. "
              "The graph shows a drying test recorded in the lab. You can open it offline without the chamber.", 1)
    paragraph("Move the pointer along either curve. The readings appear below the graph. "
              "The top curve shows air temperature. The lower one shows relative humidity (RH), "
              "a measure of how moist the air is at that temperature.", 2)
    # Use the screen controls above the same recorded plot at its export resolution.
    picture("viewer.png", 386, (0, 0, 1024, 47))
    picture("trend.png", 386)
    picture("viewer.png", 386, (0, 687, 1024, 726))
    caption("From 20 to 30 minutes, humidity falls from about 22% to 10% RH. The air stays near 40 °C.")
    paragraph("Look at the four rows below the curves. A thick line means the device was on and "
              "a thin line means it was off. A gap means the software had no reliable reading.", 3)
    paragraph("At the top right, click Copy plot (Ctrl+C), then paste the graph into your report. "
              "To save it as an image, click Save plot (Ctrl+S). The PNG file is 2400 × 1500 pixels.", 4)
    section("Open another recording")
    paragraph("Click Back to dashboard at the top left. Under History, click Open CSV to choose a "
              "saved data file. Open the original samples.csv to see the requested temperature and humidity as dashed lines. "
              "Export CSV leaves those lines out.")
    paragraph("To practice, stay on the dashboard and turn to page 2. If you’ve closed the program, "
              "open Evapo-Rate Demo from the same Start menu folder.")
    footer(1)

    page(2, "Start and stop a run")
    paragraph("For practice, look for Preview · No device at the top of the screen. The computer "
              "simulates the readings and cannot operate the chamber.")
    paragraph("On the left, enter 30 °C and 50% RH in the two Target boxes. Select Software and "
              "Hold, then click Start. You should see Recording and a rising sample count.", 1)
    picture("dashboard.png", 381, (0, 0, 1450, 745))
    caption("The large numbers show the simulated readings. The smaller numbers are the targets.")
    paragraph("Hold keeps the air near the targets. If you select Single Test before starting, the "
              "program stops adjusting each condition when it reaches its target but keeps recording.")
    paragraph("Click Channels above the graphs to see each sensor reading. To change a target, "
              "type a new value and click Apply. The same recording continues.", 2)
    paragraph("Click Stop & Save. Check that all four outputs show Off confirmed. After a "
              "successful save, the software puts the graph (trend.png) beside the readings "
              "(samples.csv). Click Saved runs, then Open Data Folder to find both files.", 3)
    section("Review your results")
    paragraph("Click Plot run for the latest graph. For an earlier run, click Saved runs and then "
              "Plot beside the date. Demo recordings are separate from chamber recordings.")
    paragraph("Click Export CSV to save a file you can open in a spreadsheet. Its eight columns give "
              "Eastern time, elapsed seconds, average temperature, average humidity and the on/off status "
              "of each device. Unknown means the program could not tell whether a device was on.")
    section("Use the chamber")
    paragraph("Close the demo and follow pages 2 and 3 of the Product Manual. The Evapo-Rate "
              "shortcut can control the chamber as soon as it opens. Check for Connected at the top.")
    paragraph("Stop All sends a command to the controller. If you see STOP NOT CONFIRMED, use the lab’s "
              "physical emergency stop. If the controls stay locked, see page 12 of the Product Manual.")
    footer(2)
    pdf.save()


if __name__ == "__main__":
    repo = Path(__file__).resolve().parents[2]
    build(repo, repo / "docs" / (TITLE + ".pdf"))
