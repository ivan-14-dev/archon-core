# tests/test_archon.py
"""
Tests unitaires complets pour ARCHON Engine
"""

import unittest
import tempfile
import os
from archon.core.archon_core import ArchonEngine, CompressionMode
from archon.core.entropy_coder import EntropyCoder
from archon.processors.hybrid_modeler import HybridModeler
from archon.format.container import ArchonContainer

class TestArchonCore(unittest.TestCase):
    """Tests pour le moteur principal"""
    
    def setUp(self):
        self.engine = ArchonEngine()
        self.test_data = {
            'text': b"Hello world! " * 1000,  # Données répétitives
            'random': os.urandom(10000),      # Données aléatoires
            'structured': b"ABCD" * 2500,     # Données structurées
        }
    
    def test_compression_modes(self):
        """Test des différents modes de compression"""
        for mode in [CompressionMode.FAST, CompressionMode.BALANCED, CompressionMode.ULTRA]:
            with self.subTest(mode=mode):
                for name, data in self.test_data.items():
                    result = self.engine.compress(data, mode)
                    self.assertIsNotNone(result)
                    
                    # Vérifie que les données compressées sont plus petites ou égales
                    if name != 'random':  # Les données aléatoires peuvent ne pas se compresser
                        self.assertLessEqual(len(result), len(data) * 1.1)  # Marge de 10%
    
    def test_round_trip(self):
        """Test compression/décompression aller-retour"""
        original = self.test_data['text']
        
        # Compression
        compressed = self.engine.compress(original, CompressionMode.BALANCED)
        
        # Décompression
        decompressed = self.engine.decompress(compressed)
        
        self.assertEqual(original, decompressed)
    
    def test_adaptive_learning(self):
        """Test de l'apprentissage adaptatif"""
        # Compresse plusieurs fois les mêmes données
        data = self.test_data['structured']
        ratios = []
        
        for i in range(5):
            result = self.engine.compress(data, CompressionMode.BALANCED)
            ratio = len(result) / len(data)
            ratios.append(ratio)
        
        # Vérifie que la compression s'améliore (ou reste stable)
        self.assertLessEqual(ratios[-1], ratios[0] * 1.1)  # Pas plus de 10% pire

class TestEntropyCoder(unittest.TestCase):
    """Tests pour l'encodeur entropique"""
    
    def setUp(self):
        self.coder = EntropyCoder()
        self.test_data = os.urandom(1000)
    
    def test_ans_encoding(self):
        """Test de l'encodage ANS"""
        encoded = self.coder.encode(self.test_data, {'coder': 'ans', 'precision': 12})
        self.assertIsInstance(encoded, bytes)
        self.assertLess(len(encoded), len(self.test_data) * 1.5)
    
    def test_range_encoding(self):
        """Test de l'encodage par plage"""
        encoded = self.coder.encode(self.test_data, {'coder': 'range', 'precision': 16})
        self.assertIsInstance(encoded, bytes)
    
    def test_adaptive_encoding(self):
        """Test de l'encodage adaptatif"""
        encoded = self.coder.encode(self.test_data, {'coder': 'adaptive', 'precision': 14})
        self.assertIsInstance(encoded, bytes)

class TestHybridModeler(unittest.TestCase):
    """Tests pour le modélisateur hybride"""
    
    def setUp(self):
        self.modeler = HybridModeler()
        self.text_data = b"Hello world! " * 100
        self.random_data = os.urandom(1000)
    
    def test_processing(self):
        """Test du traitement de données"""
        processed = self.modeler.process(self.text_data)
        self.assertIsInstance(processed, bytes)
        self.assertLess(len(processed), len(self.text_data) * 1.2)
    
    def test_statistics(self):
        """Test des statistiques"""
        self.modeler.process(self.text_data)
        stats = self.modeler.get_detailed_statistics()
        
        self.assertIn('compression_stats', stats)
        self.assertIn('efficiency_metrics', stats)
        self.assertIn('mixing_weights', stats)

class TestContainerFormat(unittest.TestCase):
    """Tests pour le format conteneur"""
    
    def setUp(self):
        self.container = ArchonContainer()
        self.test_blocks = [os.urandom(1000) for _ in range(5)]
    
    def test_container_creation(self):
        """Test de création de conteneur"""
        for i, block in enumerate(self.test_blocks):
            self.container.add_block(block, i, len(block))
        
        self.container.finalize()
        
        # Vérifie les métadonnées
        self.assertEqual(len(self.container.blocks), 5)
        self.assertGreater(self.container.get_compressed_size(), 0)
    
    def test_serialization(self):
        """Test sérialisation/désérialisation"""
        for i, block in enumerate(self.test_blocks):
            self.container.add_block(block, i, len(block))
        
        self.container.finalize()
        
        # Sérialisation
        serialized = self.container.serialize()
        self.assertIsInstance(serialized, bytes)
        
        # Désérialisation
        new_container = ArchonContainer.deserialize(serialized)
        self.assertEqual(len(new_container.blocks), 5)
    
    def test_integrity_checks(self):
        """Test des vérifications d'intégrité"""
        for i, block in enumerate(self.test_blocks):
            self.container.add_block(block, i, len(block))
        
        self.container.finalize()
        
        # Vérifie l'intégrité
        valid, invalid_blocks = self.container.validate_checksums()
        self.assertTrue(valid)
        self.assertEqual(len(invalid_blocks), 0)

class TestIntegration(unittest.TestCase):
    """Tests d'intégration complets"""
    
    def test_end_to_end_workflow(self):
        """Test du workflow complet"""
        engine = ArchonEngine()
        
        # Données de test
        original_data = b"Test data for integration testing " * 1000
        
        # Compression
        compressed_result = engine.compress(original_data, CompressionMode.ULTRA)
        
        # Vérifie que c'est un conteneur ARCHON
        self.assertIsInstance(compressed_result, (bytes, ArchonContainer))
        
        # Décompression
        if isinstance(compressed_result, ArchonContainer):
            decompressed_data = engine.decompress(compressed_result)
        else:
            decompressed_data = engine.decompress(compressed_result)
        
        # Vérifie l'intégrité
        self.assertEqual(original_data, decompressed_data)
        
        # Vérifie les statistiques du moteur
        stats = engine.get_engine_stats()
        self.assertIn('learning_cycles', stats)
        self.assertIn('compression_history_count', stats)

if __name__ == '__main__':
    # Exécute tous les tests
    unittest.main(verbosity=2)