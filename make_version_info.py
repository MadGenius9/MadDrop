"""Writes version_info.txt (the Windows 'Details' tab of MadDrop.exe) from mod_core.APP_VERSION."""
import mod_core

nums = [int(x) for x in mod_core.APP_VERSION.split('.')] + [0, 0, 0]
v = tuple(nums[:4])
text = f'''VSVersionInfo(
  ffi=FixedFileInfo(filevers={v}, prodvers={v}, mask=0x3f, flags=0x0, OS=0x40004, fileType=0x1, subtype=0x0,
                    date=(0, 0)),
  kids=[StringFileInfo([StringTable('040904B0', [
    StringStruct('CompanyName', 'MadGenius9'),
    StringStruct('FileDescription', 'MadDrop - fast FTP / FTPS / SFTP file transfer'),
    StringStruct('FileVersion', '{mod_core.APP_VERSION}'),
    StringStruct('InternalName', 'MadDrop'),
    StringStruct('OriginalFilename', 'MadDrop.exe'),
    StringStruct('ProductName', 'MadDrop'),
    StringStruct('ProductVersion', '{mod_core.APP_VERSION}')])]),
        VarFileInfo([VarStruct('Translation', [1033, 1200])])]
)
'''
with open('version_info.txt', 'w', encoding='utf-8') as fh:
    fh.write(text)
print('version_info.txt for', mod_core.APP_VERSION)
