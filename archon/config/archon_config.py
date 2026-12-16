# config/archon_config.py
"""
Configuration centralisée et gestion des paramètres ARCHON
"""

import json
import os
from typing import Dict, Any, Optional
from dataclasses import dataclass, asdict, fields
from enum import Enum
from archon.core.resource_limits import ResourceLimits
from archon.utils.file_io import atomic_binary_writer

class LogLevel(Enum):
    DEBUG = "debug"
    INFO = "info"
    WARNING = "warning"
    ERROR = "error"

class MemoryProfile(Enum):
    LOW = "low"      # < 128MB
    MEDIUM = "medium" # < 512MB  
    HIGH = "high"    # < 2GB
    ULTRA = "ultra"  # > 2GB

@dataclass
class GlobalConfig:
    """Configuration globale d'ARCHON"""
    # Performance
    max_memory_mb: int = 1024  # caps workers: 8 boost encoders fit
    max_threads: int = 1
    cache_size_mb: int = 100
    max_output_bytes: Optional[int] = None
    max_blocks: Optional[int] = None
    max_processing_seconds: Optional[float] = None
    
    # Compression
    codec: str = "auto"  # auto (lzma in boost mode, else zstd when available), zstd, zlib or lzma
    default_block_size: Optional[int] = None  # None: 1 MiB, 8 MiB in boost mode
    min_block_size: int = 1
    max_block_size: int = 8388608      # 8MB
    
    # Logging
    log_level: LogLevel = LogLevel.INFO
    log_file: Optional[str] = "archon.log"
    enable_metrics: bool = True
    
    # Sécurité
    enable_encryption: bool = False
    key_derivation_iterations: int = 100000
    
    # Apprentissage
    enable_adaptive_learning: bool = False
    enable_neural: bool = False
    enable_symbolic: bool = False
    model_cache_size: int = 50
    learning_rate: float = 0.01
    
    # Système
    temp_directory: str = "/tmp/archon"
    max_open_files: int = 1000
    io_buffer_size: int = 8192

    @classmethod
    def from_mapping(cls, values):
        if not isinstance(values, dict):
            raise TypeError("Configuration must be a dictionary")
        values = dict(values)
        aliases = {
            "block_size": "default_block_size",
            "max_workers": "max_threads",
            "adaptive_learning": "enable_adaptive_learning",
        }
        for old, new in aliases.items():
            if old in values:
                if new in values and values[new] != values[old]:
                    raise ValueError(f"Conflicting configuration keys: {old}, {new}")
                values[new] = values.pop(old)
        unknown = values.keys() - {f.name for f in fields(cls)}
        if unknown:
            raise ValueError(f"Unknown configuration keys: {sorted(unknown)}")
        if "log_level" in values:
            values["log_level"] = LogLevel(values["log_level"])
        config = cls(**values)
        errors = config.validation_errors()
        if errors:
            raise ValueError("; ".join(errors))
        return config

    def validation_errors(self):
        errors = []
        try:
            ResourceLimits(self.max_output_bytes, self.max_blocks, self.max_processing_seconds)
        except ValueError as exc:
            errors.append(str(exc))
        for key in ("max_memory_mb", "max_threads", "default_block_size",
                    "min_block_size", "max_block_size", "io_buffer_size"):
            if key == "default_block_size" and self.default_block_size is None:
                continue
            if type(getattr(self, key)) is not int or getattr(self, key) < 1:
                errors.append(f"{key} must be a positive integer")
        if errors:
            return errors
        if self.max_memory_mb < 64:
            errors.append("max_memory_mb must be at least 64")
        if self.codec not in ("auto", "zstd", "zlib", "lzma"):
            errors.append("codec must be auto, zstd, zlib or lzma")
        default = self.min_block_size if self.default_block_size is None else self.default_block_size
        if not 1 <= self.min_block_size <= default <= self.max_block_size <= 8388608:
            errors.append("Block sizes must satisfy 1 <= min <= default <= max <= 8 MiB")
        for key in ("enable_encryption", "enable_adaptive_learning",
                    "enable_neural", "enable_symbolic"):
            if getattr(self, key) is not False:
                errors.append(f"{key} is not supported by the reliable v2 pipeline")
        return errors

    def to_dict(self):
        result = asdict(self)
        result["log_level"] = LogLevel(self.log_level).value
        return result

class ConfigManager:
    """Gestionnaire central de configuration"""
    
    def __init__(self, config_file: Optional[str] = None):
        self.config_file = config_file
        self.global_config = GlobalConfig()
        self.module_configs: Dict[str, Dict[str, Any]] = {}
        self.environment_overrides: Dict[str, Any] = {}
        
        if config_file:
            self._load_config_file()
        self._load_environment_variables()
        self.global_config = GlobalConfig.from_mapping(asdict(self.global_config))
    
    def _load_environment_variables(self):
        """Charge les variables d'environnement"""
        env_mapping = {
            'ARCHON_MAX_MEMORY_MB': 'max_memory_mb',
            'ARCHON_MAX_THREADS': 'max_threads', 
            'ARCHON_CODEC': 'codec',
            'ARCHON_LOG_LEVEL': 'log_level',
            'ARCHON_ENABLE_ENCRYPTION': 'enable_encryption'
        }
        
        for env_var, config_key in env_mapping.items():
            if env_var in os.environ:
                value = os.environ[env_var]
                # Conversion des types
                if hasattr(self.global_config, config_key):
                    current_value = getattr(self.global_config, config_key)
                    if isinstance(current_value, bool):
                        if value.lower() not in ('true', '1', 'yes', 'false', '0', 'no'):
                            raise ValueError(f"Invalid boolean environment variable: {env_var}")
                        value = value.lower() in ('true', '1', 'yes')
                    elif isinstance(current_value, Enum):
                        value = type(current_value)(value)
                    elif isinstance(current_value, int):
                        value = int(value)
                    elif isinstance(current_value, float):
                        value = float(value)
                    
                    setattr(self.global_config, config_key, value)
    
    def _load_config_file(self):
        """Charge la configuration depuis un fichier"""
        with open(self.config_file, 'r', encoding='utf-8') as f:
            config_data = json.load(f)
        self.global_config = GlobalConfig.from_mapping(config_data.get('global', {}))
        self.module_configs = config_data.get('modules', {})
        if not isinstance(self.module_configs, dict):
            raise ValueError("Module configuration must be a dictionary")
    
    def save_config(self, filepath: Optional[str] = None):
        """Sauvegarde la configuration"""
        save_file = filepath or self.config_file
        if not save_file:
            return
        
        config_data = {
            'global': GlobalConfig.from_mapping(asdict(self.global_config)).to_dict(),
            'modules': self.module_configs,
            'version': '2.0.0'
        }
        
        encoded = json.dumps(config_data, indent=2).encode('utf-8')
        with atomic_binary_writer(save_file) as f:
            f.write(encoded)
    
    def get_module_config(self, module_name: str, default: Optional[Dict] = None) -> Dict[str, Any]:
        """Récupère la configuration d'un module"""
        return self.module_configs.get(module_name, default or {})
    
    def set_module_config(self, module_name: str, config: Dict[str, Any]):
        """Définit la configuration d'un module"""
        self.module_configs[module_name] = config
    
    def validate_config(self) -> tuple[bool, list[str]]:
        """Valide la configuration"""
        errors = self.global_config.validation_errors()
        return len(errors) == 0, errors
    
    def get_optimized_config(self, data_size: int, data_type: str) -> Dict[str, Any]:
        """Retourne une configuration optimisée pour des données spécifiques"""
        return GlobalConfig.from_mapping(asdict(self.global_config)).to_dict()