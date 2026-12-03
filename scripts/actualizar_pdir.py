"""PDIR-Now CHRS V11. Acumulado 07-07 Ecuador, parcial desde 22 horas.
Recupera huecos horarios usando bloques oficiales de 3 horas, sin solaparlos.
Formato oficial: int16 little-endian /100; 3000x9000; longitudes 0..360.
https://persiann.eng.uci.edu/CHRSdata/PDIRNow/PDIRNow1hourly/PDIRNow_readme.txt
"""
import os,json,gzip,math,time
from datetime import datetime,timedelta,timezone
from pathlib import Path
import requests
import numpy as np
import rasterio
from rasterio.transform import from_origin
from rasterio.features import geometry_mask
from shapely.geometry import shape,box,mapping
from shapely.ops import transform
from pyproj import Transformer
from actualizar_imerg import dibujar_jenks,actualizar_guardado,save_json
ROOT=Path(__file__).resolve().parents[1]
LOCAL=timezone(timedelta(hours=-5));NODATA=-9999.
BASE='https://persiann.eng.uci.edu/CHRSdata/PDIRNow/PDIRNow1hourly/'
BASE_3H='https://persiann.eng.uci.edu/CHRSdata/PDIRNow/PDIRNow3hourly/'

def period(day):
    end=datetime.strptime(day,'%Y-%m-%d').replace(hour=7,tzinfo=LOCAL)
    start=end-timedelta(days=1)
    return start,end,[start.astimezone(timezone.utc)+timedelta(hours=i) for i in range(24)]

def crop_indices(extent):
    xmin,ymin,xmax,ymax=extent
    if not (-180<xmin<xmax<0 and -60<ymin<ymax<60):raise RuntimeError('Limite fuera de cobertura esperada para Ecuador.')
    c0=math.floor((xmin+360)/.04);c1=math.ceil((xmax+360)/.04)
    r0=math.floor((60-ymax)/.04);r1=math.ceil((60-ymin)/.04)
    return r0,r1,c0,c1

def descargar_intervalo(inicio,horas,r0,r1,c0,c1,session):
    """Lee un producto CHRS oficial: 1h int16/100, 3h float32 en mm."""
    if horas==1:
        name=inicio.strftime('pdirnow1h%y%m%d%H.bin.gz')
        url=BASE+f'{inicio.year}/'+name
        dtype='<i2';bytes_per_value=2;scale=100.
    elif horas==3:
        name=inicio.strftime('pdirnow3h%y%m%d%H.bin.gz')
        url=BASE_3H+name
        dtype='<f4';bytes_per_value=4;scale=1.
    else:
        raise ValueError('Solo se admiten productos oficiales de 1h o 3h.')
    response=None
    for attempt in range(3):
        try:
            response=session.get(url,timeout=(20,120))
            if response.status_code==404:return None,name
            response.raise_for_status();break
        except requests.RequestException:
            if attempt==2:
                raise RuntimeError('No se pudo acceder a CHRS; se conservaran resultados anteriores.') from None
            time.sleep(3)
    try:raw=gzip.decompress(response.content)
    except (OSError,EOFError):raise RuntimeError('CHRS no devolvio un gzip valido: '+name) from None
    if len(raw)!=3000*9000*bytes_per_value:
        raise RuntimeError('Tamano inesperado para PDIR: '+name)
    a=np.frombuffer(raw,dtype=dtype).reshape(3000,9000)[r0:r1,c0:c1].astype('float64')/scale
    return a,name

def continuous_chunks(slots,now_utc,r0,r1,c0,c1,session,loader=None):
    """Construye un prefijo continuo, sin sumar dos veces ninguna hora."""
    if loader is None:loader=descargar_intervalo
    chunks=[];missing=[];i=0
    while i<len(slots):
        inicio=slots[i]
        if inicio+timedelta(hours=1)>now_utc:break
        a,name=loader(inicio,1,r0,r1,c0,c1,session)
        if a is not None:
            chunks.append({'indice':i,'horas':1,'archivo':name,'valores':a});i+=1
            print(f'PDIR: {i}/24 horas verificadas',flush=True)
            continue
        # El periodo empieza a las 12 UTC, alineado con los bloques CHRS de 3h.
        block_i=(i//3)*3;block_start=slots[block_i]
        aligned=(block_start.hour%3==0 and block_start.minute==0)
        if aligned and block_i+3<=len(slots) and block_start+timedelta(hours=3)<=now_utc:
            block,block_name=loader(block_start,3,r0,r1,c0,c1,session)
            if block is not None:
                # Sustituir tambien las horas de este bloque ya leidas, no agregarlas.
                chunks=[chunk for chunk in chunks if chunk['indice']<block_i]
                chunks.append({'indice':block_i,'horas':3,'archivo':block_name,'valores':block})
                i=block_i+3
                print(f'PDIR: hueco recuperado con {block_name}; {i}/24 horas continuas.',flush=True)
                continue
        missing.append(name);break
    return chunks,missing

def main():
    now=datetime.now(LOCAL);day=os.environ.get('FECHA_FIN','').strip() or now.date().isoformat()
    start,end,slots=period(day)
    data=ROOT/'data';folder=data/'pdir';folder.mkdir(parents=True,exist_ok=True)
    status={'fuente':'PDIR-Now CHRS','intento':now.isoformat(),'fecha_fin_solicitada':day}
    previo=json.loads((folder/(day+'.json')).read_text()) if (folder/(day+'.json')).exists() else {}
    if previo.get('intervalos')==24:
        actualizar_guardado(folder,day)
        status.update(estado='completo',mensaje='24 intervalos completos; simbologia actualizada.')
        save_json(data/'estado_pdir.json',status);return
    zones=json.loads(gzip.decompress((ROOT/'insumos/cantones.geojson.gz').read_bytes()))
    mask=json.loads((ROOT/'insumos/buffer.geojson').read_text())
    area=shape(mask['features'][0]['geometry']);r0,r1,c0,c1=crop_indices(area.bounds)
    grid=from_origin(c0*.04-360,60-r0*.04,.04,.04)
    session=requests.Session()
    chunks,missing=continuous_chunks(slots,now.astimezone(timezone.utc),r0,r1,c0,c1,session)
    horas=sum(chunk['horas'] for chunk in chunks)
    source_names=[chunk['archivo'] for chunk in chunks]
    total=np.zeros((r1-r0,c1-c0),dtype='float64');valid=np.ones(total.shape,dtype=bool)
    for chunk in chunks:
        a=chunk['valores'];ok=np.isfinite(a)&(a>=0);valid &= ok
        total+=np.where(ok,a,0.)
    recuperados=[chunk['archivo'] for chunk in chunks if chunk['horas']==3]
    if horas<22:
        status.update(estado='pendiente',mensaje=f'Disponibles {horas}/24 horas consecutivas; se requieren al menos 22. Se conserva el ultimo resultado.',faltantes=missing,horas_acumuladas=horas,fin_continuo=(start+timedelta(hours=horas)).isoformat())
        save_json(data/'estado_pdir.json',status);print(status['mensaje']);return
    if previo.get('intervalos',0)>horas:
        status.update(estado=previo.get('estado_acumulado','parcial'),mensaje='Se conserva el resultado anterior, que contiene mas horas.',horas_acumuladas=previo['intervalos'])
        save_json(data/'estado_pdir.json',status);return
    if previo.get('intervalos')==horas:
        status.update(estado='parcial',mensaje=f'Parcial: {horas}/24 horas; sin nuevos intervalos.',horas_acumuladas=horas)
        save_json(data/'estado_pdir.json',status);return
    end=start+timedelta(hours=horas)
    estado='completo' if horas==24 else 'parcial'
    work=ROOT/'.cache/pdir_salidas'/day;work.mkdir(parents=True,exist_ok=True)
    inside=geometry_mask([mapping(area)],out_shape=total.shape,transform=grid,invert=True)
    if not np.any(valid & inside):raise RuntimeError('Sin pixels validos en el limite.')
    display=valid & inside
    output=np.where(display,total,NODATA).astype('float32')
    tif=work/(day+'.tif')
    with rasterio.open(tif,'w',driver='GTiff',width=total.shape[1],height=total.shape[0],count=1,dtype='float32',crs='EPSG:4326',transform=grid,nodata=NODATA,compress='lzw') as dst:
        dst.write(output,1);dst.set_band_unit(1,'mm');dst.update_tags(inicio=start.isoformat(),fin=end.isoformat(),fuente='PDIR-Now horario CHRS',intervalos=str(horas),estado_acumulado=estado,fin_objetivo=period(day)[1].isoformat())
    # Media ponderada por area de interseccion de cada celda nativa con el canton.
    project=Transformer.from_crs(4326,32717,always_xy=True).transform
    cells=[]
    for row in range(total.shape[0]):
        for col in range(total.shape[1]):
            left,top=grid*(col,row);right,bottom=grid*(col+1,row+1)
            cell=transform(project,box(left,bottom,right,top));cells.append((cell,float(total[row,col]),bool(valid[row,col])))
    stats=[]
    for f in zones['features']:
        geom=transform(project,shape(f['geometry']));numerator=denominator=0.;maxval=None;count=0
        for cell,value,ok in cells:
            if not ok or not geom.intersects(cell):continue
            overlap=geom.intersection(cell).area
            if overlap<=0:continue
            numerator+=value*overlap;denominator+=overlap;count+=1
            maxval=value if maxval is None else max(maxval,value)
        coverage=min(1.,denominator/geom.area) if geom.area else 0.
        # No publicar una media incompleta como media de todo el canton.
        stats.append({**f['properties'],'media_mm':round(numerator/denominator,2) if denominator and coverage>=.999 else None,
            'maxima_mm':round(maxval,2) if maxval is not None and coverage>=.999 else None,
            'cobertura_valida_pct':round(100*coverage,2),'celdas':count})
    legend=dibujar_jenks(total,display,work/(day+'.png'))
    left,top=grid*(0,0);right,bottom=grid*(total.shape[1],total.shape[0])
    result={'fuente':'PDIR-Now CHRS','fecha_fin':day,'inicio':start.isoformat(),'fin':end.isoformat(),
        'generado':now.isoformat(),'producto':'pdir','estado_acumulado':estado,'horas_acumuladas':horas,'fin_objetivo':period(day)[1].isoformat(),'intervalos':horas,'unidad':'mm','bounds':[[bottom,left],[top,right]],
        'imagen':f'data/pdir/{day}.png','raster':f'data/pdir/{day}.tif',
        'resolucion':'0.04 grados (aprox. 4.4 km)','metodo_media':'Ponderada por area de interseccion con celdas nativas; solo cobertura completa.',
        'metodo_maxima':'Mayor acumulado entre celdas nativas con interseccion de area positiva.',
        'leyenda':legend,'cantones':stats,'originales':source_names,
        'intervalos_fuente':[{'archivo':c['archivo'],'horas':c['horas'],'inicio':slots[c['indice']].isoformat()} for c in chunks],
        'recuperados_3h':recuperados,
        'metodo_temporal':'Cobertura consecutiva desde 07h00 Ecuador: archivos de 1h y, ante huecos, bloques oficiales de 3h sin solapamiento.'}
    save_json(work/(day+'.json'),result)
    for extension in ['.tif','.png','.json']:
        (work/(day+extension)).replace(folder/(day+extension))
    status.update(estado=estado,mensaje=f'{estado.capitalize()}: {horas}/24 horas procesadas.',fecha_fin=day,horas_acumuladas=horas,inicio=start.isoformat(),fin=end.isoformat(),recuperados_3h=recuperados)
    save_json(data/'estado_pdir.json',status)
    print(f'PDIR: {estado}, {horas}/24 horas; acumulado y estadisticas guardados.')
if __name__=='__main__':main()
