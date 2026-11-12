import requests
import json
import re

headers = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)'}
url = 'https://www.willhaben.at/iad/immobilien/mietwohnungen/mietwohnung-angebote?rows=100'
r = requests.get(url, headers=headers)
match = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', r.text)
data = json.loads(match.group(1))
summary_list = data.get('props', {}).get('pageProps', {}).get('searchResult', {}).get('advertSummaryList', {}).get('advertSummary', [])

for ad in summary_list[:30]:
    ad_id = ad.get('id')
    det_r = requests.get(f'https://www.willhaben.at/iad/object?adId={ad_id}', headers=headers)
    m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', det_r.text)
    if not m:
        continue
    det_data = json.loads(m.group(1))
    det_ad = det_data.get('props', {}).get('pageProps', {}).get('advertDetails', {})
    attr_map = {a.get('name'): (a.get('values') or [''])[0] for a in det_ad.get('attributes', {}).get('attribute', [])}
    
    phone = attr_map.get('CONTACT/PHONE') or attr_map.get('PHONE') or attr_map.get('TELEPHONE') or ""
    
    if not phone:
        # Check advertContactDetails
        contact_details = det_ad.get('advertContactDetails', {}).get('contactDetail', [])
        for cd in contact_details:
            if cd.get('id') == 'phoneNo':
                for f in cd.get('contactDetailField', []):
                    if f.get('value'):
                        phone = f.get('value')
                        break
            if phone:
                break

    if not phone:
        org_phone = det_ad.get('organisationDetails', {}).get('orgPhone')
        if org_phone:
            phone = org_phone
            
    is_priv = attr_map.get('ISPRIVATE') == '1'
    if is_priv:
        print(f"Private ad {ad_id}: Phone = '{phone}'")
    else:
        if phone:
            print(f"Company ad {ad_id}: Phone = '{phone}'")
