import sys, os
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
import ranking

def test_cpu_socket():
    assert ranking.cpu_socket("AMD Ryzen 5 5600 @ 3.50GHz") == "AM4"
    assert ranking.cpu_socket("AMD Ryzen 7 7800X3D @ 4.20GHz") == "AM5"
    assert ranking.cpu_socket("Intel Core i5-10400F @ 2.90GHz") == "LGA1200"
    assert ranking.cpu_socket("Intel Core i5-12400 @ 2.50GHz") == "LGA1700"
    assert ranking.cpu_socket("Intel Core i3-1005G1 @ 1.20GHz") is None

def test_is_current_cpu():
    assert ranking.is_current_cpu("AMD Ryzen 5 5600 @ 3.50GHz")
    assert ranking.is_current_cpu("Intel Core i5-12400 @ 2.50GHz")
    assert not ranking.is_current_cpu("AMD Ryzen 7 2700X @ 3.70GHz")
    assert not ranking.is_current_cpu("Intel Core i7-8700K @ 3.70GHz")

def test_model_keys():
    assert ranking.cpu_model_key("AMD Ryzen 7 9800X3D - Ryzen 7 9000 Series") == "ryzen79800x3d"
    assert ranking.cpu_model_key("Intel Core Ultra 9 285K Desktop Processor") == "ultra9285k"
    assert ranking.cpu_model_key("Intel Core i5-12400F @ 2.50GHz") == "i5-12400f"
    assert ranking.cpu_model_key("AMD Ryzen Threadripper PRO 7995WX") == "threadripper7995wx"
    assert ranking.gpu_model_key("ASUS TUF Gaming GeForce RTX 5070 Ti OC") == "rtx5070ti"
    assert ranking.gpu_model_key("Sapphire PULSE Radeon RX 9070 XT 16GB") == "rx9070xt"
    assert ranking.gpu_model_key("ASRock Challenger Arc B570 10GB") == "arcb570"
    assert ranking.cpu_model_key("AMD Ryzen 5 9000 9600 Hexa-core Processor") == "ryzen59600"
    assert ranking.cpu_model_key("AMD Ryzen 5 9000 9400F 6-Core Processor") == "ryzen59400f"
    assert ranking.cpu_model_key("AMD Ryzen 7 9000 Series 9800X3D 8-Core Processor") == "ryzen79800x3d"
    assert ranking.cpu_model_key("AMD Ryzen 5 9000 9600 Hexa-core") != ranking.cpu_model_key("AMD Ryzen 5 9000 9400F 6-Core")
    assert ranking.gpu_model_key("Radeon RX 7650 GRE") == "rx7650gre"
    assert ranking.gpu_model_key("GeForce RTX 4070 Ti SUPER") == "rtx4070tisuper"
    assert ranking.gpu_model_key("GeForce RTX 5090 D") == "rtx5090d"
    assert ranking.gpu_model_key("GeForce RTX 3060 Laptop GPU") is None
    assert ranking.gpu_model_key("Radeon RX 7600S") is None
    assert not ranking.is_current_gpu("Radeon RX 7600S")


def test_mobile_cpu_variants_are_not_desktop_parts():
    assert ranking.cpu_socket("Intel Core Ultra 5 236V") is None
    assert not ranking.is_current_cpu("Intel Core Ultra 5 236V")
    assert ranking.cpu_socket("AMD Ryzen 9 7945HX3D") is None
    assert not ranking.is_current_cpu("AMD Ryzen 9 7945HX3D")


def test_desktop_memory_filter():
    assert ranking.is_desktop_memory({
        "name": "Corsair Vengeance 32 GB DDR5", "module_type": "DDR5",
        "capacity_gb": 32,
    })
    assert not ranking.is_desktop_memory({
        "name": "Samsung 32 GB DDR5 ECC Registered RDIMM", "module_type": "DDR5",
        "capacity_gb": 32,
    })
    assert not ranking.is_desktop_memory({
        "name": "Crucial 32 GB DDR5 SODIMM", "module_type": "DDR5",
        "capacity_gb": 32,
    })


def test_is_current_gpu():
    assert ranking.is_current_gpu("GeForce RTX 5070 Ti")
    assert ranking.is_current_gpu("Radeon RX 9070 XT")
    assert ranking.is_current_gpu("Intel Arc B580")
    assert not ranking.is_current_gpu("Radeon RX 6600")
    assert not ranking.is_current_gpu("Radeon RX 7600M XT")
    assert not ranking.is_current_gpu("GeForce RTX 3050 A Laptop GPU")
    assert not ranking.is_current_gpu("Radeon RX 580")


def test_quality_floors():
    assert ranking.is_quality_psu({"name": "SeaSonic Focus GX-750", "efficiency": "80+ Gold"})
    assert not ranking.is_quality_psu({"name": "Apevia Prestige", "efficiency": "80+ Gold"})
    assert not ranking.is_quality_psu({"name": "Rosewill ARC 750", "efficiency": "80+ Bronze"})
    assert ranking.is_nvme_storage({"interface": "M.2 (M)", "form_factor": "M.2-2280"})
    assert not ranking.is_nvme_storage({"interface": "SATA 6 Gb/s", "form_factor": "2.5\""})
    assert not ranking.is_nvme_storage({"interface": "M.2 (B+M)", "form_factor": "M.2-2280"})


def test_current_storage():
    base = {"storage_type": "SSD", "interface": "M.2 (M)", "form_factor": "M.2-2280", "capacity_gb": 1000}
    assert ranking.is_current_storage({**base, "name": "Samsung 990 Pro"})
    assert ranking.is_current_storage({**base, "name": "Crucial T500"})
    assert ranking.is_current_storage({**base, "name": "Team Group T-Force G50 EVO 4TB"})
    assert ranking.is_current_storage({**base, "name": "WD_BLACK 2TB SN850X NVMe"})
    assert not ranking.is_current_storage({**base, "name": "Crucial P5"})
    assert not ranking.is_current_storage({**base, "name": "Refurbished Crucial P310 1TB"})
    assert not ranking.is_current_storage({**base, "name": "Intel 665p"})
    assert not ranking.is_current_storage({**base, "name": "Crucial P1"})
    assert not ranking.is_current_storage({**base, "name": "ADATA Swordfish"})
    assert not ranking.is_current_storage({**base, "name": "Mushkin Enhanced Helix-L"})
    assert not ranking.is_current_storage(
        {"storage_type": "SSD", "interface": "M.2 (B+M)", "form_factor": "M.2-2280", "name": "Western Digital Blue"})


def test_current_psu():
    assert ranking.is_current_psu({"name": "NZXT C", "efficiency": "80+ Gold"})
    assert ranking.is_current_psu({"name": "SeaSonic FOCUS GX-750", "efficiency": "80+ Gold"})
    assert ranking.is_current_psu({"name": "Corsair RM850x (2024)", "efficiency": "80+ Gold"})
    assert ranking.is_current_psu({"name": "New Brand 850W", "efficiency": "80+ Gold", "atx_version": "3.1"})
    assert not ranking.is_current_psu({"name": "NZXT C", "efficiency": "80+ Gold", "atx_version": "2.0"})
    assert not ranking.is_current_psu({"name": "SeaSonic S12III 650W", "efficiency": "80+ Bronze"})
    assert not ranking.is_current_psu({"name": "Silverstone Essential", "efficiency": "80+ Gold"})
    assert not ranking.is_current_psu({"name": "Silverstone Strider", "efficiency": "80+ Gold"})
    assert not ranking.is_current_psu({"name": "Corsair RMx (2018)", "efficiency": "80+ Gold"})


def test_consumer_memory():
    assert ranking.is_consumer_memory({"module_type": "DDR5", "capacity_gb": 32, "name": "G.Skill Flare X5 32 GB"})
    assert not ranking.is_consumer_memory({"module_type": "DDR4", "capacity_gb": 32, "name": "Corsair Vengeance 32 GB"})
    assert not ranking.is_consumer_memory(
        {"module_type": "DDR5", "capacity_gb": 32, "error_correction": "ECC / Registered", "name": "Samsung 32 GB"})
    assert not ranking.is_consumer_memory({"module_type": "DDR5", "capacity_gb": 64, "name": "Crucial CT2K32G56C46S5 64 GB"})
    assert not ranking.is_consumer_memory({"module_type": "DDR5", "capacity_gb": 32, "name": "Kingston FURY Impact 32 GB"})
    assert not ranking.is_consumer_memory(
        {"module_type": "DDR5", "capacity_gb": 16, "name": "Silicon Power SP016GBSVU480F02 16 GB"})
    assert not ranking.is_consumer_memory({"module_type": "DDR5", "capacity_gb": 32, "name": "KingSpec DDR5 32 GB"})
    assert ranking.is_consumer_memory({"module_type": "DDR5", "capacity_gb": 32, "name": "Corsair Vengeance 32 GB"})

def test_used_parts_are_not_eligible():
    row = {"name": "Refurbished Samsung 990 Pro 1TB", "price": 100,
           "storage_type": "SSD", "capacity_gb": 1000}
    assert not ranking.is_eligible("storage", row)
    row["name"] = "Samsung 990 Pro 1TB"
    assert ranking.is_eligible("storage", row)


def test_case_fit():
    assert ranking.case_fits_board({"form_factor": "ATX"}, {"form_factor": "ATX Mid Tower"})
    assert not ranking.case_fits_board({"form_factor": "ATX"}, {"form_factor": "MicroATX Mini Tower"})
    assert ranking.case_fits_board({"form_factor": "Mini ITX"}, {"form_factor": "HTPC"})

def test_board_ram():
    assert ranking.board_ram_type({"socket": "AM4"}) == "DDR4"
    assert ranking.board_ram_type({"socket": "LGA1700", "name": "X D4"}) == "DDR4"
    assert ranking.board_ram_type({"socket": "LGA1700", "name": "X /D5"}) == "DDR5"
    assert ranking.board_ram_type({"socket": "LGA1700", "name": "X"}) == "DDR5"

def test_psu():
    assert ranking.psu_required_watts({"tdp": 65}, {"score": 10000}) == 65 + 180 + 150