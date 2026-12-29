"""
Extractor for Brazilian Poultry Reproduction Facilities data from MAPA SIPEA
Downloads facility registration data and tracks when each facility was first observed.
"""
import pandas as pd
import requests as rq
import numpy as np
from datetime import datetime
import os, io, ssl, urllib3, warnings
import logging
from pathlib import Path
import sys

# Add the parent directory to the Python path
sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from import_utils import save_dataset, ensure_datasets_dir, get_datasets_dir

from requests.adapters import HTTPAdapter

# Offline compatibility.
from offline_io import track_run, record_series  # noqa: E402
OFFLINE_ENABLED = True

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)

# Suppress warnings
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
warnings.simplefilter(action='ignore', category=FutureWarning)

class TLSAdapter(HTTPAdapter):
    def init_poolmanager(self, *args, **kwargs):
        context = ssl.create_default_context()
        context.check_hostname=True
        context.verify_mode = ssl.CERT_REQUIRED
        kwargs['ssl_context'] = context
        return super(TLSAdapter, self).init_poolmanager(*args, **kwargs)

class BrazilPoultryReproductionFacilitiesExtractor:
    """Extractor for Brazilian Poultry Reproduction Facilities data from MAPA SIPEA"""
    
    def __init__(self):
        """Initialize the extractor"""
        self.url = 'https://dados.agricultura.gov.br/dataset/52a01565-72d6-410e-b21b-64035831a7be/resource/837ed03c-e030-4304-8028-359224d6811b/download/sipeagroavesreproducao.csv'
        self.filename = 'BR_POULTRY_REPRODUCTION_FACILITIES.csv'
        self.session = rq.Session()
        self.session.mount('https://', TLSAdapter())

    def fetch_data(self):
        """Fetch data from the MAPA SIPEA CSV endpoint"""
        try:
            logger.info("Fetching poultry reproduction facilities data from MAPA SIPEA")
            
            # Download the CSV file
            response = self.session.get(self.url, verify=True)
            response.raise_for_status()
            
            # Ensure proper encoding
            response.encoding = 'utf-8'
            
            # Read CSV with semicolon separator
            df = pd.read_csv(io.StringIO(response.text), sep=';', encoding='utf-8')
            
            logger.info(f"Successfully fetched {len(df)} records from source")
            return df
            
        except Exception as e:
            logger.error(f"Error fetching data: {str(e)}")
            raise

    def parse_classification(self, classification):
        """Parse classification into facility_type and breeding_level"""
        if pd.isna(classification):
            return 'Ranch', 'Unknown'
        
        classification_upper = str(classification).upper()
        
        # Determine facility type
        if 'INCUBATÓRIO' in classification_upper or 'INCUBATORIO' in classification_upper:
            facility_type = 'Incubatory'
        else:
            facility_type = 'Ranch'
        
        # Determine breeding level (from pure breeds to layers)
        if 'LINHAS PURAS' in classification_upper or 'LINHA PURA' in classification_upper:
            level = 'Pure Lines'
        elif 'BISAVOSEIRO' in classification_upper:
            level = 'Great-grandparent'
        elif 'AVOSEIRO' in classification_upper:
            level = 'Grandparent'
        elif 'MATRIZEIRO' in classification_upper:
            level = 'Parent/Breeder'
        elif 'RECRIA' in classification_upper:
            level = 'Rearing'
        elif 'POSTURA COMERCIAL' in classification_upper or 'POSTURA' in classification_upper:
            level = 'Commercial Laying'
        elif 'SPF' in classification_upper or 'LIVRES DE PATÓGENOS' in classification_upper:
            level = 'SPF (Specific Pathogen Free)'
        elif 'VACINAS' in classification_upper or 'OVOS CONTROLADOS' in classification_upper:
            level = 'Vaccine Production'
        elif 'CLASSIFICAÇÃO' in classification_upper or 'SELEÇÃO' in classification_upper:
            level = 'Classification/Selection'
        else:
            level = 'Other'
        
        return facility_type, level

    def process_data(self, df):
        """Process and standardize the data"""
        try:
            # Filter to only active status
            if 'STATUS_DO_REGISTRO' in df.columns:
                initial_count = len(df)
                df = df[df['STATUS_DO_REGISTRO'].str.strip().str.upper() == 'ATIVO'].copy()
                logger.info(f"Filtered to active status: {initial_count} -> {len(df)} records")
            
            # Rename columns to English and standardize
            column_mapping = {
                'UNIDADE_DA_FEDERACAO': 'state',
                'MUNICIPIO': 'municipality',
                'NUMERO_REGISTRO_ESTABELECIMENTO': 'registration_number',
                'STATUS_DO_REGISTRO': 'status',
                'RAZAO_SOCIAL': 'company_name',
                'ATIVIDADE': 'activity_type',
                'ESPECIE': 'species',
                'CLASSIFICACAO': 'classification'
            }
            
            df = df.rename(columns=column_mapping)
            
            # Select only the columns we need (excluding activity_area)
            df = df[['state', 'municipality', 'registration_number', 'status', 'company_name', 
                     'activity_type', 'species', 'classification']]
            
            # Clean up whitespace
            for col in df.columns:
                if df[col].dtype == 'object':
                    df[col] = df[col].str.strip()
            
            # Parse classification into facility_type and breeding_level
            # Keep the original classification text as well
            classification_results = df['classification'].apply(self.parse_classification)
            df['facility_type'] = classification_results.apply(lambda x: x[0])
            df['breeding_level'] = classification_results.apply(lambda x: x[1])
            
            # Keep the original classification column (don't drop it)
            
            # Set status to always be "Ativo" since we filtered for it
            df['status'] = 'Ativo'
            
            logger.info(f"Processed {len(df)} records")
            return df
            
        except Exception as e:
            logger.error(f"Error processing data: {str(e)}")
            raise

    def merge_with_existing(self, new_df):
        """Merge new data with existing historical data, preserving first_seen_date"""
        try:
            datasets_dir = get_datasets_dir()
            file_path = datasets_dir / self.filename
            
            today = datetime.now().date()
            
            if file_path.exists():
                logger.info(f"Loading existing historical data from {file_path}")
                existing_df = pd.read_csv(file_path)
                
                # Remove any temporary columns that might exist
                if 'registration_number_str' in existing_df.columns:
                    existing_df = existing_df.drop(columns=['registration_number_str'])
                
                # Handle legacy files: if they have old structure, reprocess classification
                if 'classification' in existing_df.columns and 'facility_type' not in existing_df.columns:
                    logger.info("Detected legacy file structure. Reprocessing classification columns...")
                    classification_results = existing_df['classification'].apply(self.parse_classification)
                    existing_df['facility_type'] = classification_results.apply(lambda x: x[0])
                    existing_df['breeding_level'] = classification_results.apply(lambda x: x[1])
                    # Keep the original classification column
                
                # Remove activity_area if it exists (legacy column)
                if 'activity_area' in existing_df.columns:
                    existing_df = existing_df.drop(columns=['activity_area'])
                
                # Filter to only active records (in case legacy file has cancelled records)
                if 'status' in existing_df.columns:
                    initial_existing_count = len(existing_df)
                    existing_df = existing_df[existing_df['status'].str.strip().str.upper() == 'ATIVO'].copy()
                    if initial_existing_count != len(existing_df):
                        logger.info(f"Filtered existing records to active status: {initial_existing_count} -> {len(existing_df)} records")
                
                # Ensure status is "Ativo" for existing records
                existing_df['status'] = 'Ativo'
                
                # Ensure date columns are datetime
                if 'first_seen_date' in existing_df.columns:
                    existing_df['first_seen_date'] = pd.to_datetime(existing_df['first_seen_date']).dt.date
                if 'last_updated_date' in existing_df.columns:
                    existing_df['last_updated_date'] = pd.to_datetime(existing_df['last_updated_date']).dt.date
                
                # Get existing registration numbers
                existing_registration_numbers = set(existing_df['registration_number'].astype(str))
                
                # Identify new records
                new_df['registration_number_str'] = new_df['registration_number'].astype(str)
                new_records = new_df[~new_df['registration_number_str'].isin(existing_registration_numbers)].copy()
                existing_records = new_df[new_df['registration_number_str'].isin(existing_registration_numbers)].copy()
                
                # Add date columns to new records
                new_records['first_seen_date'] = today
                new_records['last_updated_date'] = today
                new_records = new_records.drop(columns=['registration_number_str'])
                
                # Update last_updated_date for existing records that appear in new data
                existing_records_reg_nums = set(existing_records['registration_number'].astype(str))
                existing_df['last_updated_date'] = existing_df.apply(
                    lambda row: today if str(row['registration_number']) in existing_records_reg_nums
                    else (pd.to_datetime(row['last_updated_date']).date() if pd.notna(row['last_updated_date']) else None),
                    axis=1
                )
                
                # Merge: update existing records with new data (preserving first_seen_date)
                existing_df = existing_df.set_index('registration_number')
                existing_records = existing_records.set_index('registration_number')

                # Drop duplicates in existing_records to avoid Series indexing issues
                existing_records = existing_records[~existing_records.index.duplicated(keep='last')]

                # Update existing records with new data, but preserve first_seen_date and last_updated_date
                cols_to_update = [c for c in existing_records.columns
                                  if c not in ['first_seen_date', 'last_updated_date', 'registration_number_str']]
                existing_df.update(existing_records[cols_to_update])
                # Update last_updated_date for matched records
                matched_idx = existing_df.index.isin(existing_records.index)
                existing_df.loc[matched_idx, 'last_updated_date'] = today

                existing_df = existing_df.reset_index()
                
                # Ensure no temporary columns remain
                if 'registration_number_str' in existing_df.columns:
                    existing_df = existing_df.drop(columns=['registration_number_str'])
                
                # Combine existing and new records
                combined_df = pd.concat([existing_df, new_records], ignore_index=True)
                
                # Final cleanup - remove any temporary columns
                if 'registration_number_str' in combined_df.columns:
                    combined_df = combined_df.drop(columns=['registration_number_str'])
                
                logger.info(f"Merged data: {len(existing_df)} existing records, {len(new_records)} new records")
                logger.info(f"Total records: {len(combined_df)}")
                
                return combined_df
            else:
                # No existing file, all records are new
                logger.info("No existing historical data found. All records will be marked as new.")
                new_df['first_seen_date'] = today
                new_df['last_updated_date'] = today
                return new_df
                
        except Exception as e:
            logger.error(f"Error merging with existing data: {str(e)}")
            raise

    def save_to_csv(self, df):
        """Save the processed data to CSV"""
        try:
            # Remove any temporary columns
            if 'registration_number_str' in df.columns:
                df = df.drop(columns=['registration_number_str'])
            
            # Ensure date columns are strings for CSV export
            if 'first_seen_date' in df.columns:
                df['first_seen_date'] = df['first_seen_date'].astype(str)
            if 'last_updated_date' in df.columns:
                df['last_updated_date'] = df['last_updated_date'].astype(str)
            
            output_path = save_dataset(df, self.filename, index=False)
            logger.info(f"Data saved to {output_path}")
        except Exception as e:
            logger.error(f"Error saving data: {str(e)}")
            raise

    def extract(self):
        """Extract and process the data"""
        # Fetch new data
        raw_df = self.fetch_data()
        
        # Process and standardize
        processed_df = self.process_data(raw_df)
        
        # Merge with existing historical data
        merged_df = self.merge_with_existing(processed_df)
        
        # Save to CSV
        self.save_to_csv(merged_df)
        
        return merged_df

def run():
    """Run the extractor"""
    with track_run("br_poultry_reproduction_facilities") as stats:
        extractor = BrazilPoultryReproductionFacilitiesExtractor()
        df = extractor.extract()

        if df.empty:
            return df

        # Registry data (not a time-series): one row per facility.
        # Encode `date` = first_seen_date (stable anchor), `value` = 1
        # (facility count; sum across dims gives counts by slice),
        # dims = all facility attributes so the dashboard can filter.
        supa = df.copy()
        if "first_seen_date" in supa.columns:
            supa["date"] = pd.to_datetime(supa["first_seen_date"], errors="coerce")
        else:
            supa["date"] = pd.Timestamp(datetime.now().date())
        supa = supa.dropna(subset=["date"])

        def _to_str(v):
            if pd.isna(v):
                return None
            return str(v).strip()

        def _build_dims(row):
            return {
                "registration_number": _to_str(row.get("registration_number")),
                "state": _to_str(row.get("state")),
                "municipality": _to_str(row.get("municipality")),
                "company_name": _to_str(row.get("company_name")),
                "activity_type": _to_str(row.get("activity_type")),
                "species": _to_str(row.get("species")),
                "classification": _to_str(row.get("classification")),
                "facility_type": _to_str(row.get("facility_type")),
                "breeding_level": _to_str(row.get("breeding_level")),
            }

        supa["value"] = 1
        supa["dims"] = supa.apply(_build_dims, axis=1)
        supa = supa[["date", "value", "dims"]]

        result = record_series(
            supa,
            series_id="BR_POULTRY_REPRODUCTION_FACILITIES",
            run_id=stats["run_id"],
        )
        stats["rows_written"] += result.rows_written
        stats["rows_added"] += result.rows_added
        stats["rows_revised"] += result.rows_revised

        logger.info(
            f"Compatibility hook: processed {result.rows_written}, added {result.rows_added}, "
            f"revised {result.rows_revised}"
        )
        return df

if __name__ == "__main__":
    run()

