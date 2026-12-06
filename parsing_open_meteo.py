import requests
import pandas as pd
import json
import sqlite3
from datetime import datetime
import time
from typing import Optional, Dict, List
import os


CONFIG = {
    "overpass_url": "https://overpass-api.de/api/interpreter",
    "db_path": "project.db",
    "output_csv": "raw_parks_osm.csv",
    "city_bbox": {
        "south": 55.5,
        "west": 37.3,
        "north": 55.9,
        "east": 37.9
    },
    "timeout": 180,
    "user_agent": "ParkCast/1.0 (student project, course Prognostic-Analytical Systems)"
}

def build_overpass_query(bbox: Dict) -> str:
    query = f"""
    [out:json][timeout:{CONFIG['timeout']}];
    (
      node["leisure"="park"]({bbox['south']},{bbox['west']},{bbox['north']},{bbox['east']});
      way["leisure"="park"]({bbox['south']},{bbox['west']},{bbox['north']},{bbox['east']});
      relation["leisure"="park"]({bbox['south']},{bbox['west']},{bbox['north']},{bbox['east']});
    );
    out center tags;
    """
    return query


def fetch_parks_from_osm() -> Optional[pd.DataFrame]:
    query = build_overpass_query(CONFIG['city_bbox'])
    
    session = requests.Session()
    from requests.adapters import HTTPAdapter
    from urllib3.util.retry import Retry
    
    retry_strategy = Retry(
        total=3,
        backoff_factor=5,
        status_forcelist=[429, 500, 502, 503, 504],
        allowed_methods=["POST"]
    )
    adapter = HTTPAdapter(max_retries=retry_strategy)
    session.mount("https://", adapter)
    session.headers.update({
        "User-Agent": CONFIG["user_agent"],
        "Accept": "application/json",
    })
    
    try:
        print(f"[{datetime.now().strftime('%H:%M:%S')}] Отправка запроса к Overpass API...")
        print(f"Bounding box: {CONFIG['city_bbox']}")
        
        response = session.post(
            CONFIG['overpass_url'],
            data={'data': query},
            timeout=CONFIG['timeout'] + 30
        )
        if response.status_code == 406:
            raise requests.exceptions.HTTPError(
                "406 Not Acceptable: Overpass отклонил запрос (проверьте User-Agent, частоту и объём запросов)",
                response=response)
        if response.status_code == 429:
            raise requests.exceptions.HTTPError(
                "429 Too Many Requests: слишком частые запросы к Overpass, повторите позже", response=response)
        response.raise_for_status()
        
        data = response.json()
        elements = data.get('elements', [])
        
        print(f"[{datetime.now().strftime('%H:%M:%S')}] Получено {len(elements)} объектов из OSM")
        
        parks_data = []
        for element in elements:
            if element.get('type') not in ['node', 'way', 'relation']:
                continue
                
            tags = element.get('tags', {})
            
            lat = element.get('lat') or element.get('center', {}).get('lat')
            lon = element.get('lon') or element.get('center', {}).get('lon')
            
            if lat is None or lon is None:
                continue
            
            park_info = {
                'osm_id': element.get('id'),
                'osm_type': element.get('type'),
                'name': tags.get('name', 'Без названия'),
                'latitude': lat,
                'longitude': lon,
                'area_sqm': tags.get('area'),
                'surface': tags.get('surface', 'unknown'),
                'wheelchair': tags.get('wheelchair', 'unknown'),
                'opening_hours': tags.get('opening_hours'),
                'website': tags.get('website'),
                'description': tags.get('description'),
                'amenity_toilets': 'yes' if tags.get('toilets') == 'yes' else 'no',
                'amenity_cafe': 'yes' if tags.get('cafe') == 'yes' else 'no',
                'leisure_playground': 'yes' if tags.get('playground') == 'yes' else 'no',
                'sport': tags.get('sport'),
                'access': tags.get('access', 'public')
            }
            
            parks_data.append(park_info)
        
        if not parks_data:
            print("Парки не найдены в заданной области.")
            return None
        
        df = pd.DataFrame(parks_data)
        
        df = df.drop_duplicates(subset=['latitude', 'longitude'], keep='first')
        
        print(f"[{datetime.now().strftime('%H:%M:%S')}] Успешно обработано {len(df)} уникальных парков")
        return df
        
    except requests.exceptions.Timeout:
        print(f"[{datetime.now().strftime('%H:%M:%S')}] ОШИБКА: Таймаут запроса к Overpass API")
        log_etl('OSM_Parks', 'Failed', 0, 'Timeout')
        return None
    except requests.exceptions.RequestException as e:
        print(f"[{datetime.now().strftime('%H:%M:%S')}] ОШИБКА: {e}")
        log_etl('OSM_Parks', 'Failed', 0, str(e))
        return None
    except Exception as e:
        print(f"[{datetime.now().strftime('%H:%M:%S')}] НЕПРЕДВИДЕННАЯ ОШИБКА: {e}")
        log_etl('OSM_Parks', 'Failed', 0, str(e))
        return None


def save_to_raw_layer(df: pd.DataFrame):
    df.to_csv(CONFIG['output_csv'], index=False, encoding='utf-8')
    print(f"[{datetime.now().strftime('%H:%M:%S')}] Данные сохранены в {CONFIG['output_csv']}")
    
    conn = sqlite3.connect(CONFIG['db_path'])
    df.to_sql('raw_parks_osm', conn, if_exists='replace', index=False)
    conn.close()
    
    log_etl('OSM_Parks', 'Success', len(df), 'OK')


def log_etl(source: str, status: str, rows: int, message: str):
    conn = sqlite3.connect(CONFIG['db_path'])
    
    conn.execute('''
        CREATE TABLE IF NOT EXISTS etl_load_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp TEXT,
            source TEXT,
            status TEXT,
            rows_loaded INTEGER,
            message TEXT
        )
    ''')
    
    log_df = pd.DataFrame([{
        'timestamp': datetime.now().isoformat(),
        'source': source,
        'status': status,
        'rows_loaded': rows,
        'message': message
    }])
    
    log_df.to_sql('etl_load_log', conn, if_exists='append', index=False)
    conn.close()


def is_incremental_load_needed() -> bool:
    conn = sqlite3.connect(CONFIG['db_path'])
    try:
        result = pd.read_sql_query(
            "SELECT timestamp FROM etl_load_log WHERE source='OSM_Parks' AND status='Success' ORDER BY timestamp DESC LIMIT 1",
            conn
        )
        if not result.empty:
            last_load = datetime.fromisoformat(result.iloc[0]['timestamp'])
            hours_since_last = (datetime.now() - last_load).total_seconds() / 3600
            print(f"Последняя загрузка была {hours_since_last:.1f} часов назад")
            return hours_since_last > 24
        return True
    except:
        return True
    finally:
        conn.close()


def main():
    print("=" * 60)
    print("ПАРСИНГ ПАРКОВ ИЗ OPENSTREETMAP")
    print("=" * 60)
    
    if not is_incremental_load_needed():
        print("Инкрементальная загрузка не требуется. Данные актуальны.")
        return
    
    df_parks = fetch_parks_from_osm()
    
    if df_parks is not None and not df_parks.empty:
        print("\n--- ПРОВЕРКИ КАЧЕСТВА ДАННЫХ ---")
        
        null_names = df_parks['name'].isnull().sum()
        print(f"Парков без названия: {null_names} ({null_names/len(df_parks)*100:.1f}%)")
        
        if 'area_sqm' in df_parks.columns:
            negative_areas = (df_parks['area_sqm'].dropna() < 0).sum()
            print(f"Парков с отрицательной площадью: {negative_areas}")
        
        duplicates = df_parks.duplicated(subset=['osm_id']).sum()
        print(f"Дубликатов по OSM ID: {duplicates}")
        
        print("\n--- ПРИМЕР ДАННЫХ ---")
        print(df_parks[['name', 'latitude', 'longitude', 'area_sqm', 'surface']].head(10))
        
        save_to_raw_layer(df_parks)
        
        print("\n" + "=" * 60)
        print(f"УСПЕШНО ЗАГРУЖЕНО {len(df_parks)} ПАРКОВ")
        print("=" * 60)
    else:
        print("Не удалось загрузить данные из OSM.")

if __name__ == "__main__":
    main()
