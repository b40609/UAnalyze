import sys
import os
from pathlib import Path
from uanalyze_reporter import UAnalyzeReporter

def main():
    reporter = UAnalyzeReporter()
    print("Generating full decision report for 2449...")
    
    scorecard = reporter.generate_scorecard("2449", custom_growth_1_5=18.0)
    inst_report = reporter.generate_institutional_report("2449")
    
    full_output = f"{scorecard}\n\n{'='*60}\n\n{inst_report}"
    
    output_path = Path(__file__).parent / "sample_report_2449.md"
    with open(output_path, "w", encoding="utf-8") as f:
        f.write(full_output)
        
    print(f"Report saved to {output_path}")

if __name__ == "__main__":
    main()
